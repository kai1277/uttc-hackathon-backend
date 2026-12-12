"""AI の利用回数・費用制限（AI-01-L）。SQLite と Gemini のフェイクで判定ロジックと API を検証する。

排他制御（advisory lock）と同時実行の検証は実 PostgreSQL（tests/test_ai_quota_postgres.py）。
SQLite ではロックを取らないので、ここでは同時実行の正しさを判断しない。
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from google.genai import _api_client
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from app.config import Settings, get_settings
from app.integrations.gemini import GeminiError, get_gemini_client
from app.main import create_app
from app.models import AiUsageEvent, Category, User
from app.repositories import ai_usage as ai_usage_repo
from app.services import ai_quota
from app.services.ai_quota import AiQuotaLimits, RateLimitExceededError
from tests.sqlite_users import add_user, create_users_engine, install_db, install_verifier

URL = "/api/ai/description"
AUTH = {"Authorization": "Bearer tok-a"}
AUTH_B = {"Authorization": "Bearer tok-b"}
CATEGORY_ID = uuid.UUID("0b6f7c2e-1a2b-4c3d-8e4f-5a6b7c8d9e01")
LIMITS = AiQuotaLimits(user_per_minute=5, user_per_day=50, global_per_day=500)
NOON = datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)
RATE_LIMITED = {
    "error": {
        "code": "rate_limit_exceeded",
        "message": "AI の利用回数の上限に達しました。時間をおいて再度お試しください",
        "details": None,
    }
}


class Clock:
    """ai_usage_repo.current_time の差し替え（ロック取得後に読まれる基準時刻）。"""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self, _db) -> datetime:
        return self.now


class FakeGemini:
    def __init__(self, text: str = "説明文です。", error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.calls = 0

    def generate_text(self, prompt, *, config=None):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.text


@pytest.fixture
def db_env(monkeypatch):
    engine = create_users_engine()
    Category.__table__.create(engine)
    AiUsageEvent.__table__.create(engine)
    factory = install_db(monkeypatch, engine)
    users = {
        "a": add_user(factory, "uid-a", "a").id,
        "b": add_user(factory, "uid-b", "b").id,
    }
    with factory() as db:
        db.add(Category(id=CATEGORY_ID, name="靴"))
        db.commit()
    clock = Clock(NOON)
    monkeypatch.setattr(ai_usage_repo, "current_time", clock)
    yield factory, users, clock
    engine.dispose()


def _seed(factory, user_id, *times: datetime) -> None:
    with factory() as db:
        for t in times:
            db.add(AiUsageEvent(user_id=user_id, created_at=t))
        db.commit()


def _count(factory, user_id=None) -> int:
    with factory() as db:
        stmt = select(func.count()).select_from(AiUsageEvent)
        if user_id is not None:
            stmt = stmt.where(AiUsageEvent.user_id == user_id)
        return db.execute(stmt).scalar_one()


def _reserve(factory, user_id, limits=LIMITS) -> None:
    with factory() as db:
        ai_quota.reserve(db, user_id, limits)


def _retry_after(factory, user_id, limits=LIMITS) -> int:
    with pytest.raises(RateLimitExceededError) as info:
        _reserve(factory, user_id, limits)
    err = info.value
    assert err.status_code == 429 and err.code == "rate_limit_exceeded" and err.details is None
    assert err.headers == {"Retry-After": str(err.retry_after_seconds)}
    return err.retry_after_seconds


# ---------------------------------------------------------------- 判定ロジック（service）


def test_user_minute_limit(db_env):
    factory, users, clock = db_env
    for i in range(5):
        clock.now = NOON + timedelta(seconds=i)
        _reserve(factory, users["a"])
    clock.now = NOON + timedelta(seconds=10)
    # 最古（NOON）が窓から外れるのは NOON + 60 秒 → 残り 50 秒
    assert _retry_after(factory, users["a"]) == 50
    assert _count(factory, users["a"]) == 5  # 超過したリクエストは数えない


def test_user_minute_window_boundary(db_env):
    factory, users, clock = db_env
    _seed(factory, users["a"], *[NOON + timedelta(milliseconds=i) for i in range(5)])

    clock.now = NOON + timedelta(seconds=59, microseconds=999_999)
    assert _retry_after(factory, users["a"]) == 1  # 端数は切り上げ、最小 1 秒

    clock.now = NOON + timedelta(seconds=60)  # 時刻 t の利用は t + 60 秒で数えなくなる
    _reserve(factory, users["a"])
    assert _count(factory, users["a"]) == 6


def test_retry_after_counts_events_beyond_lowered_limit(db_env):
    """上限を下げて件数が上限を超えている場合、上限未満になるまでの時間を返す。"""
    factory, users, clock = db_env
    _seed(factory, users["a"], *[NOON + timedelta(seconds=i * 10) for i in range(5)])
    clock.now = NOON + timedelta(seconds=45)
    limits = AiQuotaLimits(user_per_minute=3, user_per_day=50, global_per_day=500)
    # 5 件中 3 件目（NOON+20）が外れれば 2 件 → NOON+80 − NOON+45 = 35 秒
    assert _retry_after(factory, users["a"], limits) == 35


def test_user_daily_limit_and_utc_boundary(db_env):
    factory, users, clock = db_env
    day = datetime(2026, 12, 12, tzinfo=UTC)
    _seed(factory, users["a"], *[day + timedelta(minutes=i) for i in range(50)])

    clock.now = datetime(2026, 12, 12, 23, 59, 30, tzinfo=UTC)
    assert _retry_after(factory, users["a"]) == 30  # 翌 UTC 0 時まで

    clock.now = datetime(2026, 12, 13, 0, 0, 0, tzinfo=UTC)
    _reserve(factory, users["a"])  # UTC 0 時に切り替わる


def test_utc_day_is_not_local_time(db_env):
    """日次は UTC。JST の 0 時（UTC 15 時）では切り替わらない。"""
    factory, users, clock = db_env
    _seed(
        factory,
        users["a"],
        *[datetime(2026, 12, 12, 1, tzinfo=UTC) + timedelta(minutes=i) for i in range(50)],
    )
    clock.now = datetime(2026, 12, 12, 15, 0, 1, tzinfo=UTC)  # JST 12/13 0:00:01
    assert _retry_after(factory, users["a"]) == 9 * 3600 - 1


def test_global_daily_limit_is_shared_between_users(db_env):
    factory, users, clock = db_env
    limits = AiQuotaLimits(user_per_minute=5, user_per_day=50, global_per_day=3)
    _reserve(factory, users["a"], limits)
    _reserve(factory, users["a"], limits)
    _reserve(factory, users["b"], limits)
    clock.now = datetime(2026, 12, 12, 22, 0, tzinfo=UTC)
    assert _retry_after(factory, users["b"], limits) == 7200
    assert _retry_after(factory, users["a"], limits) == 7200
    assert _count(factory) == 3


def test_user_limits_are_per_user(db_env):
    factory, users, clock = db_env
    _seed(factory, users["a"], *[NOON] * 5)
    clock.now = NOON + timedelta(seconds=1)
    _retry_after(factory, users["a"])
    _reserve(factory, users["b"])  # 他のユーザーの毎分上限には影響しない


def test_multiple_limits_return_longest_wait(db_env):
    factory, users, clock = db_env
    limits = AiQuotaLimits(user_per_minute=2, user_per_day=2, global_per_day=500)
    _seed(factory, users["a"], NOON, NOON)
    clock.now = NOON + timedelta(seconds=1)
    # 毎分（59 秒）と日次（12 時間 − 1 秒）の両方を超過 → すべて解除されるまで
    assert _retry_after(factory, users["a"], limits) == 12 * 3600 - 1


def test_events_before_today_and_window_are_ignored(db_env):
    factory, users, clock = db_env
    yesterday = datetime(2026, 12, 11, 23, 59, 59, tzinfo=UTC)
    _seed(factory, users["a"], *[yesterday] * 60)
    clock.now = datetime(2026, 12, 12, 0, 1, tzinfo=UTC)
    _reserve(factory, users["a"])


def test_reserve_records_lock_time(db_env):
    factory, users, clock = db_env
    clock.now = NOON + timedelta(seconds=7)
    _reserve(factory, users["a"])
    with factory() as db:
        created = db.execute(select(AiUsageEvent.created_at)).scalar_one()
    assert created.replace(tzinfo=UTC) == NOON + timedelta(seconds=7)


def test_reserve_requires_fresh_transaction(db_env):
    factory, users, _ = db_env
    with factory() as db:
        db.execute(select(User))  # ロック前に始まったトランザクションでは判定しない
        with pytest.raises(RuntimeError):
            ai_quota.reserve(db, users["a"], LIMITS)
    assert _count(factory) == 0


def test_reserve_db_error_rolls_back(db_env, monkeypatch):
    factory, users, _ = db_env

    def broken(*args, **kwargs):
        raise OperationalError("SELECT", {}, Exception("secret-detail"))

    monkeypatch.setattr(ai_usage_repo, "add", broken)
    with factory() as db:
        with pytest.raises(OperationalError):
            ai_quota.reserve(db, users["a"], LIMITS)
        assert not db.in_transaction()  # ロックを持ち続けない
    assert _count(factory) == 0


# ---------------------------------------------------------------- 設定（環境変数）


def test_limit_defaults():
    s = Settings(_env_file=None)
    assert AiQuotaLimits.from_settings(s) == LIMITS
    assert s.ai_description_max_output_tokens == 2048
    assert s.gemini_timeout_seconds == 30


def test_limits_from_environment(monkeypatch):
    monkeypatch.setenv("AI_RATE_LIMIT_USER_PER_MINUTE", "2")
    monkeypatch.setenv("AI_RATE_LIMIT_USER_PER_DAY", "7")
    monkeypatch.setenv("AI_RATE_LIMIT_GLOBAL_PER_DAY", "9")
    monkeypatch.setenv("AI_DESCRIPTION_MAX_OUTPUT_TOKENS", "512")
    s = Settings(_env_file=None)
    assert AiQuotaLimits.from_settings(s) == AiQuotaLimits(2, 7, 9)
    assert s.ai_description_max_output_tokens == 512


@pytest.mark.parametrize(
    "name",
    [
        "AI_RATE_LIMIT_USER_PER_MINUTE",
        "AI_RATE_LIMIT_USER_PER_DAY",
        "AI_RATE_LIMIT_GLOBAL_PER_DAY",
        "AI_DESCRIPTION_MAX_OUTPUT_TOKENS",
    ],
)
@pytest.mark.parametrize("value", ["0", "-1", "1.5", "abc", ""])
def test_limits_must_be_positive_integers(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_sdk_does_not_retry_without_retry_options():
    """共通クライアントは retry_options=None。

    SDK はその場合 1 回だけ試行する（暗黙の再試行なし）。
    """
    stop = _api_client.retry_args(None)["stop"]
    assert stop.max_attempt_number == 1


# ---------------------------------------------------------------- API


@pytest.fixture
def api(db_env, monkeypatch):
    factory, users, clock = db_env
    install_verifier(
        monkeypatch, {"tok-a": "uid-a", "tok-b": "uid-b", "tok-new": "uid-unregistered"}
    )
    app = create_app()

    def make(gemini) -> TestClient:
        app.dependency_overrides[get_gemini_client] = lambda: gemini
        return TestClient(app, raise_server_exceptions=False)

    return make, factory, users, clock


def test_api_user_minute_limit_returns_429_without_calling_gemini(api):
    make, factory, users, clock = api
    gemini = FakeGemini()
    client = make(gemini)
    for _ in range(5):
        assert client.post(URL, json={"name": "時計"}, headers=AUTH).status_code == 200
    clock.now = NOON + timedelta(seconds=15)
    res = client.post(URL, json={"name": "時計"}, headers=AUTH)

    assert res.status_code == 429
    assert res.json() == RATE_LIMITED
    assert res.headers["Retry-After"] == "45"
    assert gemini.calls == 5
    assert _count(factory, users["a"]) == 5
    # 他のユーザーは使える
    assert client.post(URL, json={"name": "時計"}, headers=AUTH_B).status_code == 200


def test_api_global_limit_response_hides_internal_info(api, monkeypatch):
    make, factory, users, clock = api
    monkeypatch.setenv("AI_RATE_LIMIT_GLOBAL_PER_DAY", "1")
    get_settings.cache_clear()  # create_app で読み込み済みの設定を捨てる
    gemini = FakeGemini()
    client = make(gemini)
    assert client.post(URL, json={"name": "時計"}, headers=AUTH_B).status_code == 200
    res = client.post(URL, json={"name": "時計"}, headers=AUTH)

    assert res.status_code == 429
    assert res.json() == RATE_LIMITED  # どの上限か・件数・他ユーザーの情報は返さない
    assert res.headers["Retry-After"] == str(12 * 3600)
    assert str(users["b"]) not in res.text
    assert gemini.calls == 1


def test_api_limit_changed_by_environment(api, monkeypatch):
    make, _, _, _ = api
    monkeypatch.setenv("AI_RATE_LIMIT_USER_PER_MINUTE", "1")
    get_settings.cache_clear()  # create_app で読み込み済みの設定を捨てる
    gemini = FakeGemini()
    client = make(gemini)
    assert client.post(URL, json={"name": "時計"}, headers=AUTH).status_code == 200
    assert client.post(URL, json={"name": "時計"}, headers=AUTH).status_code == 429
    assert gemini.calls == 1


def test_api_max_output_tokens_from_environment(api, monkeypatch):
    make, _, _, _ = api
    monkeypatch.setenv("AI_DESCRIPTION_MAX_OUTPUT_TOKENS", "300")
    get_settings.cache_clear()  # create_app で読み込み済みの設定を捨てる
    calls = []

    class Recording(FakeGemini):
        def generate_text(self, prompt, *, config=None):
            calls.append(config)
            return super().generate_text(prompt, config=config)

    assert make(Recording()).post(URL, json={"name": "時計"}, headers=AUTH).status_code == 200
    assert calls[0].max_output_tokens == 300


@pytest.mark.parametrize(
    ("headers", "body", "status"),
    [
        ({}, {"name": "時計"}, 401),
        ({"Authorization": "Bearer garbage"}, {"name": "時計"}, 401),
        ({"Authorization": "Bearer tok-new"}, {"name": "時計"}, 403),
        (AUTH, {"name": ""}, 422),
        (AUTH, {"name": "時計", "image": "x"}, 422),
        (AUTH, {"name": "時計", "category_id": str(uuid.uuid4())}, 400),
    ],
)
def test_api_rejected_before_reservation_is_not_counted(api, headers, body, status):
    make, factory, _, _ = api
    gemini = FakeGemini()
    res = make(gemini).post(URL, json=body, headers=headers)
    assert res.status_code == status
    assert gemini.calls == 0
    assert _count(factory) == 0


def test_api_unregistered_user_cannot_consume_quota(api, monkeypatch):
    make, factory, _, _ = api
    monkeypatch.setenv("AI_RATE_LIMIT_GLOBAL_PER_DAY", "1")
    get_settings.cache_clear()  # create_app で読み込み済みの設定を捨てる
    client = make(FakeGemini())
    for _ in range(3):
        res = client.post(URL, json={"name": "時計"}, headers={"Authorization": "Bearer tok-new"})
        assert res.status_code == 403
    assert client.post(URL, json={"name": "時計"}, headers=AUTH).status_code == 200


@pytest.mark.parametrize(
    "gemini",
    [
        FakeGemini(error=GeminiError("TimeoutError")),
        FakeGemini(error=GeminiError("ServerError")),
        FakeGemini(text="   "),
    ],
)
def test_api_gemini_failure_after_reservation_keeps_quota_and_does_not_retry(api, gemini):
    make, factory, users, _ = api
    res = make(gemini).post(URL, json={"name": "時計"}, headers=AUTH)
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "ai_unavailable"
    assert gemini.calls == 1  # 再試行しない
    assert _count(factory, users["a"]) == 1  # 利用枠は返却しない


def test_api_quota_db_error_does_not_call_gemini(api, monkeypatch, caplog):
    make, factory, _, _ = api

    def broken(*args, **kwargs):
        raise OperationalError("INSERT", {}, Exception("secret-detail"))

    monkeypatch.setattr(ai_usage_repo, "add", broken)
    gemini = FakeGemini()
    with caplog.at_level("DEBUG"):
        res = make(gemini).post(URL, json={"name": "時計"}, headers=AUTH)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "internal_error"
    assert gemini.calls == 0
    assert _count(factory) == 0
    assert "secret-detail" not in res.text and "secret-detail" not in caplog.text


def test_api_lock_error_does_not_call_gemini(api, monkeypatch):
    make, _, _, _ = api

    def lock_timeout(_db):
        raise OperationalError("SELECT pg_advisory_xact_lock", {}, Exception("lock timeout"))

    monkeypatch.setattr(ai_usage_repo, "lock_quota", lock_timeout)
    gemini = FakeGemini()
    res = make(gemini).post(URL, json={"name": "時計"}, headers=AUTH)
    assert res.status_code == 500
    assert gemini.calls == 0


def test_openapi_documents_429_with_retry_after():
    spec = create_app().openapi()
    res429 = spec["paths"][URL]["post"]["responses"]["429"]
    assert res429["headers"]["Retry-After"]["schema"] == {"type": "integer", "minimum": 1}
    assert res429["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/CommonErrorResponse"
    }
