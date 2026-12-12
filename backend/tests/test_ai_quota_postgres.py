"""AI の利用回数制限（AI-01-L）の排他制御を実 PostgreSQL 16 で検証する。

別々の DB 接続（NullPool。スレッドごとに 1 接続）から同時に利用枠を確保し、
advisory lock により上限を超えて許可されないことを確認する。

tests/test_migration_postgres.py と同じ使い捨て PostgreSQL（compose とは別ポート・ボリュームなし）:

    docker run -d --rm --name furima-pg-test -p 127.0.0.1:55432:5432 \\
        -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=furima postgres:16
    MIGRATION_TEST_PG_PORT=55432 pytest -q tests/test_ai_quota_postgres.py
    docker stop furima-pg-test

テストの最初と最後に downgrade base を実行し、空の状態に戻す。
"""

import argparse
import os
import threading
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.models import AiUsageEvent, User
from app.repositories import ai_usage as ai_usage_repo
from app.schemas.ai import AiDescriptionRequest
from app.services import ai_description, ai_quota
from app.services.ai_quota import AiQuotaLimits, RateLimitExceededError

pytestmark = pytest.mark.skipif(
    not os.environ.get("MIGRATION_TEST_PG_PORT"),
    reason="使い捨て PostgreSQL がある場合のみ（MIGRATION_TEST_PG_PORT=<port>）",
)

BACKEND = Path(__file__).resolve().parents[1]
INITIAL_REVISION = "4f662c8e9ef3"


@pytest.fixture
def pg(monkeypatch, tmp_path):
    import migrations.target as target_module

    port = int(os.environ["MIGRATION_TEST_PG_PORT"])
    assert port != 5432, "共有の docker compose DB（5432）は使わない"
    monkeypatch.setitem(target_module.LOCAL_COMPOSE_DB, "port", port)
    monkeypatch.chdir(tmp_path)  # backend/.env を読まない

    def alembic(cmd: str, *args) -> None:
        cfg = Config()
        cfg.set_main_option("script_location", str(BACKEND / "migrations"))
        cfg.set_main_option("path_separator", "os")
        cfg.cmd_opts = argparse.Namespace(x=["target=local"])
        getattr(command, cmd)(cfg, *args)

    url = target_module.local_compose_url("127.0.0.1")

    def make_factory(**connect_args) -> sessionmaker:
        # NullPool: セッションごとに新しい DB 接続を使う（同時実行は別々の接続から）
        engine = sqlalchemy.create_engine(
            url, poolclass=NullPool, connect_args={"hostaddr": "127.0.0.1", **connect_args}
        )
        engines.append(engine)
        return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    engines: list = []
    alembic("downgrade", "base")
    try:
        yield alembic, make_factory
    finally:
        for engine in engines:
            engine.dispose()
        alembic("downgrade", "base")


@pytest.fixture
def factory(pg):
    alembic, make_factory = pg
    alembic("upgrade", "head")
    return make_factory()


def _users(factory, n: int) -> list[uuid.UUID]:
    with factory() as db:
        users = [User(firebase_uid=f"SYNTH-UID-{uuid.uuid4()}", display_name="u") for _ in range(n)]
        db.add_all(users)
        db.commit()
        return [u.id for u in users]


def _count(factory, user_id=None) -> int:
    with factory() as db:
        stmt = select(func.count()).select_from(AiUsageEvent)
        if user_id is not None:
            stmt = stmt.where(AiUsageEvent.user_id == user_id)
        return db.execute(stmt).scalar_one()


class CountingGemini:
    def __init__(self) -> None:
        self.calls = 0
        self._lock = threading.Lock()

    def generate_text(self, prompt, *, config=None):
        with self._lock:
            self.calls += 1
        return "説明文です。"


def _run_concurrently(factory, user_ids: list[uuid.UUID], settings: Settings):
    """user_ids の各要素につき 1 スレッド・1 接続で M1 のユースケースを同時に実行する。"""
    gemini = CountingGemini()
    barrier = threading.Barrier(len(user_ids))
    outcomes: Counter = Counter()
    retry_afters: list[int] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(user_id: uuid.UUID) -> None:
        try:
            with factory() as db:
                db.connection()  # 接続を先に確立してから一斉に開始する
                db.rollback()
                barrier.wait(timeout=15)
                try:
                    ai_description.generate_for_user(
                        db, gemini, user_id, AiDescriptionRequest(name="時計"), settings
                    )
                    outcome = "ok"
                except RateLimitExceededError as e:
                    outcome = "limited"
                    with lock:
                        retry_afters.append(e.retry_after_seconds)
            with lock:
                outcomes[outcome] += 1
        except BaseException as e:  # noqa: BLE001
            with lock:
                errors.append(e)

    threads = [threading.Thread(target=worker, args=(u,)) for u in user_ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, [type(e).__name__ for e in errors]
    return outcomes, gemini, retry_afters


def _settings(**limits) -> Settings:
    return Settings(_env_file=None, google_cloud_project=None, **limits)


def test_same_user_concurrent_requests_do_not_exceed_minute_limit(factory):
    (user,) = _users(factory, 1)
    settings = _settings(ai_rate_limit_user_per_minute=5)

    outcomes, gemini, retry_afters = _run_concurrently(factory, [user] * 30, settings)

    assert outcomes == {"ok": 5, "limited": 25}
    assert gemini.calls == 5  # 上限超過のリクエストでは Gemini を呼ばない
    assert _count(factory, user) == 5  # 超過したリクエストは数えない
    assert all(1 <= r <= 60 for r in retry_afters)


def test_same_user_concurrent_requests_do_not_exceed_daily_limit(factory):
    (user,) = _users(factory, 1)
    settings = _settings(ai_rate_limit_user_per_minute=100, ai_rate_limit_user_per_day=7)

    outcomes, gemini, _ = _run_concurrently(factory, [user] * 25, settings)

    assert outcomes == {"ok": 7, "limited": 18}
    assert gemini.calls == 7
    assert _count(factory, user) == 7


def test_different_users_concurrent_requests_do_not_exceed_global_limit(factory):
    users = _users(factory, 12)
    settings = _settings(ai_rate_limit_global_per_day=10)

    # 12 ユーザー × 3 リクエスト = 36 件を同時に送る。ユーザー単位の上限（5/分）には達しない
    outcomes, gemini, retry_afters = _run_concurrently(factory, users * 3, settings)

    assert outcomes == {"ok": 10, "limited": 26}
    assert gemini.calls == 10
    assert _count(factory) == 10
    now = datetime.now(UTC)
    until_midnight = (now.replace(hour=0, minute=0, second=0, microsecond=0)
                      + timedelta(days=1) - now).total_seconds()
    assert all(abs(r - until_midnight) <= 120 for r in retry_afters)


@pytest.mark.parametrize("isolation", [None, "repeatable read", "serializable"])
def test_read_after_lock_sees_previous_commit(pg, isolation):
    """ロック待ちの間に先行トランザクションが commit した利用履歴を、ロック取得後の判定が参照する。

    サーバー（接続）の既定の分離レベルが READ COMMITTED 以外でも、利用枠の確保は
    READ COMMITTED に固定されるので結果は同じ。
    """
    alembic, make_factory = pg
    alembic("upgrade", "head")
    options = {}
    if isolation:
        # PostgreSQL の起動オプションでは空白をバックスラッシュでエスケープする。
        options["options"] = "-c default_transaction_isolation=" + isolation.replace(" ", r"\ ")
    factory = make_factory(**options)
    with factory() as db:
        assert db.scalar(text("SHOW transaction_isolation")) == (isolation or "read committed")
    (user,) = _users(factory, 1)
    limits = AiQuotaLimits(user_per_minute=1, user_per_day=50, global_per_day=500)

    holder_ready = threading.Event()
    result: dict = {}

    def contender() -> None:
        holder_ready.wait()
        with factory() as db:
            try:
                ai_quota.reserve(db, user, limits)
                result["outcome"] = "ok"
            except RateLimitExceededError:
                result["outcome"] = "limited"
            except BaseException as e:  # noqa: BLE001
                result["outcome"] = type(e).__name__

    with factory() as holder:
        ai_usage_repo.lock_quota(holder)
        ai_usage_repo.add(holder, user, ai_usage_repo.current_time(holder))
        thread = threading.Thread(target=contender)
        thread.start()
        holder_ready.set()
        _wait_until_lock_waiter(factory)  # 相手がロック待ちに入ったことを確認してから commit
        holder.commit()
    thread.join(timeout=30)

    assert result["outcome"] == "limited"
    assert _count(factory, user) == 1


def _wait_until_lock_waiter(factory, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with factory() as db:
            waiting = db.execute(
                text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
            ).scalar_one()
        if waiting:
            return
        time.sleep(0.02)
    raise AssertionError("lock waiter not observed")


def test_lock_timeout_fails_without_calling_gemini(factory, monkeypatch):
    """ロックを取得できない場合は確保に失敗し、Gemini を呼ばない（利用履歴も増えない）。"""
    monkeypatch.setattr(ai_usage_repo, "AI_QUOTA_LOCK_TIMEOUT", "200ms")
    (user,) = _users(factory, 1)
    gemini = CountingGemini()

    with factory() as holder:
        ai_usage_repo.lock_quota(holder)
        with factory() as db:
            with pytest.raises(OperationalError) as info:
                ai_description.generate_for_user(
                    db, gemini, user, AiDescriptionRequest(name="時計"), _settings()
                )
            assert info.value.orig.sqlstate == "55P03"  # lock_not_available
            assert not db.in_transaction()
        holder.rollback()

    assert gemini.calls == 0
    assert _count(factory) == 0


def test_reservation_uses_db_clock_after_lock(factory):
    (user,) = _users(factory, 1)
    with factory() as db:
        db_before = db.execute(select(func.clock_timestamp())).scalar_one()
        db.rollback()
        ai_quota.reserve(db, user, AiQuotaLimits(5, 50, 500))
        created = db.execute(select(AiUsageEvent.created_at)).scalar_one()
        db.rollback()
    assert created >= db_before
    assert created.utcoffset() is not None


def test_minute_window_boundary_on_postgres(factory, monkeypatch):
    """実 PostgreSQL の timestamptz でも、窓の境界（t + 60 秒で解除）が同じであること。"""
    (user,) = _users(factory, 1)
    base = datetime(2026, 12, 12, 12, tzinfo=UTC)
    with factory() as db:
        db.add_all([AiUsageEvent(user_id=user, created_at=base) for _ in range(5)])
        db.commit()
    limits = AiQuotaLimits(5, 50, 500)

    monkeypatch.setattr(ai_usage_repo, "current_time", lambda _db: base + timedelta(seconds=59.5))
    with factory() as db, pytest.raises(RateLimitExceededError) as info:
        ai_quota.reserve(db, user, limits)
    assert info.value.retry_after_seconds == 1

    monkeypatch.setattr(ai_usage_repo, "current_time", lambda _db: base + timedelta(seconds=60))
    with factory() as db:
        ai_quota.reserve(db, user, limits)
    assert _count(factory, user) == 6


def test_migration_keeps_existing_data_and_fk(pg):
    alembic, make_factory = pg
    factory = make_factory()
    alembic("upgrade", INITIAL_REVISION)
    (user,) = _users(factory, 1)

    alembic("upgrade", "head")
    with factory() as db:
        db.add(AiUsageEvent(user_id=user))
        db.commit()
        # 存在しないユーザーは登録できない（FK）
        db.add(AiUsageEvent(user_id=uuid.uuid4()))
        with pytest.raises(IntegrityError) as info:
            db.commit()
        assert info.value.orig.diag.constraint_name == "fk_ai_usage_events_user_id_users"
        db.rollback()
        # 利用履歴のあるユーザーは削除できない（RESTRICT。当日の件数を減らさない）
        with pytest.raises(IntegrityError):
            db.execute(text("DELETE FROM users WHERE id = :id"), {"id": user})
        db.rollback()

    alembic("downgrade", "-1")
    with factory() as db:
        assert db.execute(text("SELECT to_regclass('public.ai_usage_events')")).scalar() is None
        assert db.execute(select(func.count()).select_from(User)).scalar_one() == 1
    alembic("upgrade", "head")
    with factory() as db:
        assert db.execute(select(func.count()).select_from(User)).scalar_one() == 1
