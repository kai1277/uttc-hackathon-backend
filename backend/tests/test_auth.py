"""認証マトリクス（docs/api-contract.md §1.2・§1.3）の検証。

不要・任意・必須・登録の 4 種類のテスト用エンドポイントで、依存関数の振る舞いを確認する。
ID トークンの検証はフェイク（tests/sqlite_users.py）。SDK を通す検証は tests/test_firebase.py。
"""

import logging

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from firebase_admin import auth as fb_auth

from app.dependencies.auth import (
    WWW_AUTHENTICATE_INVALID,
    WWW_AUTHENTICATE_MISSING,
    CurrentUser,
    FirebaseUid,
    OptionalCurrentUser,
    get_current_user,
)
from app.integrations import firebase
from app.main import create_app
from tests.sqlite_users import add_user, create_users_engine, install_db, install_verifier

REGISTERED_UID = "uid-registered"
NEW_UID = "uid-new"
TOKENS = {
    "tok-registered": REGISTERED_UID,
    "tok-new": NEW_UID,
    "tok-expired": firebase.InvalidTokenError("expired"),
    "tok-down": firebase.AuthUnavailableError(),
}


def make_app():
    app = create_app()
    router = APIRouter(prefix="/api/test-auth")

    @router.get("/none")
    def none() -> dict:
        return {"ok": True}

    @router.get("/optional")
    def optional(user: OptionalCurrentUser) -> dict:
        return {"user": user.display_name if user else None}

    @router.get("/required")
    def required(user: CurrentUser) -> dict:
        return {"user": user.display_name}

    @router.post("/registration")
    def registration(uid: FirebaseUid) -> dict:
        return {"uid_len": len(uid)}

    app.include_router(router)
    return app


@pytest.fixture
def env(monkeypatch):
    engine = create_users_engine()
    factory = install_db(monkeypatch, engine)
    add_user(factory, REGISTERED_UID, "たろう")
    verifier = install_verifier(monkeypatch, TOKENS)
    client = TestClient(make_app())
    yield client, verifier
    engine.dispose()


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def assert_401(res, www_authenticate: str) -> None:
    assert res.status_code == 401
    assert res.headers["www-authenticate"] == www_authenticate
    assert res.json()["error"]["code"] == "unauthorized"
    assert res.json()["error"]["details"] is None


# ---------------------------------------------------------------- 認証不要


@pytest.mark.parametrize(
    "headers",
    [
        {},
        bearer("tok-registered"),
        bearer("garbage"),
        bearer("tok-down"),
        {"Authorization": "Basic x"},
    ],
)
def test_none_ignores_authorization_header(env, headers):
    client, verifier = env
    res = client.get("/api/test-auth/none", headers=headers)
    assert res.status_code == 200
    assert verifier.calls == []


# ---------------------------------------------------------------- 任意認証


def test_optional_without_header_is_anonymous(env):
    client, verifier = env
    res = client.get("/api/test-auth/optional")
    assert res.status_code == 200
    assert res.json() == {"user": None}
    assert verifier.calls == []


def test_optional_with_registered_user(env):
    client, _ = env
    res = client.get("/api/test-auth/optional", headers=bearer("tok-registered"))
    assert res.json() == {"user": "たろう"}


@pytest.mark.parametrize("token", ["garbage", "tok-expired"])
def test_optional_with_invalid_token_is_401(env, token):
    client, _ = env
    assert_401(
        client.get("/api/test-auth/optional", headers=bearer(token)), WWW_AUTHENTICATE_INVALID
    )


def test_optional_with_malformed_header_is_401(env):
    client, _ = env
    res = client.get("/api/test-auth/optional", headers={"Authorization": "Basic abc"})
    assert_401(res, WWW_AUTHENTICATE_INVALID)


def test_optional_unregistered_is_403(env):
    client, _ = env
    res = client.get("/api/test-auth/optional", headers=bearer("tok-new"))
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "user_not_registered"


def test_optional_auth_unavailable_is_503(env):
    client, _ = env
    res = client.get("/api/test-auth/optional", headers=bearer("tok-down"))
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "auth_unavailable"


# ---------------------------------------------------------------- 必須認証・登録


@pytest.mark.parametrize(
    ("method", "path"),
    [("get", "/api/test-auth/required"), ("post", "/api/test-auth/registration")],
)
class TestRequiredAndRegistration:
    def test_missing_header(self, env, method, path):
        client, _ = env
        res = client.request(method, path)
        assert_401(res, WWW_AUTHENTICATE_MISSING)
        assert res.json()["error"]["message"] == "認証が必要です"

    @pytest.mark.parametrize(
        "value",
        [
            "Basic abc",
            "Bearer",
            "Bearer ",
            "Bearer   ",
            "Token abc",
            "Bearer a b",
            "Bearer " + "x" * 9000,
        ],
    )
    def test_malformed_header(self, env, method, path, value):
        client, verifier = env
        res = client.request(method, path, headers={"Authorization": value})
        assert_401(res, WWW_AUTHENTICATE_INVALID)
        assert res.json()["error"]["message"] == "認証情報が無効です。再度ログインしてください"
        assert verifier.calls == []

    def test_multiple_authorization_headers(self, env, method, path):
        client, _ = env
        res = client.request(
            method,
            path,
            headers=[("Authorization", "Bearer tok-registered"), ("Authorization", "Bearer x")],
        )
        assert_401(res, WWW_AUTHENTICATE_INVALID)

    @pytest.mark.parametrize("token", ["garbage", "tok-expired"])
    def test_invalid_token(self, env, method, path, token):
        client, _ = env
        assert_401(client.request(method, path, headers=bearer(token)), WWW_AUTHENTICATE_INVALID)

    def test_auth_unavailable(self, env, method, path):
        client, _ = env
        res = client.request(method, path, headers=bearer("tok-down"))
        assert res.status_code == 503
        assert res.json()["error"]["code"] == "auth_unavailable"
        assert "www-authenticate" not in res.headers

    def test_scheme_is_case_insensitive(self, env, method, path):
        client, _ = env
        res = client.request(method, path, headers={"Authorization": "bearer tok-registered"})
        assert res.status_code == 200


def test_required_registered_user(env):
    client, _ = env
    res = client.get("/api/test-auth/required", headers=bearer("tok-registered"))
    assert res.json() == {"user": "たろう"}


def test_required_unregistered_is_403(env):
    client, _ = env
    res = client.get("/api/test-auth/required", headers=bearer("tok-new"))
    assert res.status_code == 403
    assert res.json()["error"] == {
        "code": "user_not_registered",
        "message": "ユーザー登録が必要です",
        "details": None,
    }


def test_registration_accepts_unregistered_valid_token(env):
    client, _ = env
    res = client.post("/api/test-auth/registration", headers=bearer("tok-new"))
    assert res.status_code == 200


def test_current_user_can_be_overridden(env):
    """他タスクは Firebase を呼ばずに get_current_user を差し替えてテストできる。"""
    client, verifier = env

    class Stub:
        display_name = "stub"

    client.app.dependency_overrides[get_current_user] = lambda: Stub()
    assert client.get("/api/test-auth/required").json() == {"user": "stub"}
    assert verifier.calls == []


# ---------------------------------------------------------------- ログ・Emulator
# （Emulator のテストは実際の firebase.verify_id_token を使う）


def test_token_is_not_logged(env, caplog):
    client, _ = env
    token = "SYNTH-TOKEN-should-not-be-logged"
    with caplog.at_level(logging.DEBUG, logger="uvicorn.error"):
        client.get("/api/test-auth/required", headers=bearer(token))
    assert "category=invalid" in caplog.text
    assert token not in caplog.text


def test_emulator_env_rejects_authentication(monkeypatch, caplog):
    engine = create_users_engine()
    install_db(monkeypatch, engine)
    host = "127.0.0.1:9099"
    monkeypatch.setenv("FIREBASE_AUTH_EMULATOR_HOST", host)
    monkeypatch.setenv("FIREBASE_PROJECT_ID", "test-project")
    called = []
    monkeypatch.setattr(fb_auth, "verify_id_token", lambda *a, **k: called.append(1))
    client = TestClient(make_app())
    with caplog.at_level(logging.DEBUG, logger="uvicorn.error"):
        for method, path in [
            ("get", "/api/test-auth/required"),
            ("get", "/api/test-auth/optional"),
            ("post", "/api/test-auth/registration"),
        ]:
            res = client.request(method, path, headers=bearer("any-token"))
            assert res.status_code == 503
            assert res.json()["error"]["code"] == "auth_unavailable"
    assert called == []
    assert host not in caplog.text
    engine.dispose()
