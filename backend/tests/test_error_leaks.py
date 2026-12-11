"""5xx のレスポンス・アプリケーションログに例外の詳細が漏れないこと（BE01-02）と、
HTTPException のヘッダー（WWW-Authenticate / Allow）が維持されること。"""

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.dependencies import db as db_dep
from app.dependencies.db import DbSession
from app.main import app as served_app
from app.main import create_app
from app.safe_logging import SafeExcInfoFilter, logger

SECRET = "SYNTH-SECRET-5xx-deadbeef"


@pytest.fixture
def client(monkeypatch):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (email TEXT PRIMARY KEY)"))
    monkeypatch.setattr(db_dep, "get_session_factory", lambda: sessionmaker(bind=engine))

    app = create_app()

    @app.get("/test/runtime")
    def runtime() -> dict:
        raise RuntimeError(f"password={SECRET}")

    @app.post("/test/db")
    def db_error(db: DbSession) -> dict:
        # 2 回目で一意制約違反。SQLAlchemy の例外文字列には SQL とパラメーターが入る
        for _ in range(2):
            db.execute(text("INSERT INTO users (email) VALUES (:email)"), {"email": SECRET})
        db.commit()
        return {}

    @app.get("/test/http500")
    def http500() -> dict:
        raise HTTPException(status_code=500, detail=f"internal: {SECRET}")

    @app.get("/test/http/{status_code}")
    def http_5xx(status_code: int) -> dict:
        raise HTTPException(status_code=status_code, detail=SECRET, headers={"Retry-After": "5"})

    @app.get("/test/http401")
    def http401() -> dict:
        raise HTTPException(
            status_code=401, detail="認証が必要です", headers={"WWW-Authenticate": "Bearer"}
        )

    yield TestClient(app)
    engine.dispose()


def assert_no_secret(res, caplog):
    assert SECRET not in res.text
    assert SECRET not in str(res.headers)
    assert SECRET not in caplog.text
    for record in caplog.records:
        assert record.exc_info is None or SECRET not in str(record.exc_info[1])


def test_unexpected_runtime_error(client, caplog):
    with caplog.at_level("DEBUG"):
        res = client.get("/test/runtime")
    assert res.status_code == 500
    assert res.json() == {
        "error": {
            "code": "internal_error",
            "message": "サーバー内部でエラーが発生しました",
            "details": None,
        }
    }
    assert "error_type=RuntimeError" in caplog.text
    assert "route=/test/runtime" in caplog.text
    assert_no_secret(res, caplog)


def test_db_error(client, caplog):
    with caplog.at_level("DEBUG"):
        res = client.post("/test/db")
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "internal_error"
    assert "error_type=IntegrityError" in caplog.text
    assert "category=database" in caplog.text
    assert_no_secret(res, caplog)


def test_explicit_http_exception_500(client, caplog):
    with caplog.at_level("DEBUG"):
        res = client.get("/test/http500")
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "internal_error"
    assert res.json()["error"]["message"] == "サーバー内部でエラーが発生しました"
    assert_no_secret(res, caplog)


@pytest.mark.parametrize(
    ("status_code", "code"),
    [(501, "not_implemented"), (502, "bad_gateway"), (503, "service_unavailable"),
     (504, "gateway_timeout"), (507, "server_error")],
)
def test_other_5xx(client, caplog, status_code, code):
    with caplog.at_level("DEBUG"):
        res = client.get(f"/test/http/{status_code}")
    assert res.status_code == status_code
    assert res.json()["error"]["code"] == code
    assert res.headers["retry-after"] == "5"  # ヘッダーは維持する
    assert_no_secret(res, caplog)


def test_401_keeps_www_authenticate(client):
    res = client.get("/test/http401")
    assert res.status_code == 401
    assert res.headers["www-authenticate"] == "Bearer"
    assert res.json()["error"] == {
        "code": "unauthorized",
        "message": "認証が必要です",
        "details": None,
    }


def test_405_keeps_allow_header():
    res = TestClient(served_app).delete("/health")
    assert res.status_code == 405
    assert res.headers["allow"] == "GET"
    assert res.json()["error"]["code"] == "method_not_allowed"


def test_filter_is_installed_and_strips_exc_info(caplog):
    """logger.exception() を呼んでも、uvicorn.error には例外メッセージが出ない。"""
    assert any(isinstance(f, SafeExcInfoFilter) for f in logger.filters)
    with caplog.at_level("DEBUG"):
        try:
            raise ValueError(SECRET)
        except ValueError:
            logger.exception("something failed")
    assert "something failed" in caplog.text
    assert "error_type=ValueError" in caplog.text
    assert SECRET not in caplog.text
