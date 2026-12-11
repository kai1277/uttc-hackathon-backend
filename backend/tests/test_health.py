from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_root():
    assert client.get("/").status_code == 200


def test_health():
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"


SECRET = "SYNTH-SECRET-health-4d1c"


def _forbid_gemini_network(monkeypatch):
    """公開 Gemini ヘルスチェックが SDK の初期化も推論も行わないことを確認するための罠。"""
    from google import genai

    from app.integrations import gemini

    def boom(*_, **__):
        raise AssertionError("public health check must not touch the Gemini SDK")

    monkeypatch.setattr(genai, "Client", boom)
    monkeypatch.setattr(gemini, "_create_genai_client", boom)
    monkeypatch.setattr(gemini.GeminiClient, "generate_text", boom)


def test_health_gemini_configured_without_network(monkeypatch):
    _forbid_gemini_network(monkeypatch)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", f"proj-{SECRET}")
    monkeypatch.setenv("GEMINI_MODEL", f"model-{SECRET}")
    res = client.get("/health/gemini")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "detail": "Gemini configured"}
    assert SECRET not in res.text
    assert "global" not in res.text  # リージョンも返さない


def test_health_gemini_not_configured(monkeypatch):
    _forbid_gemini_network(monkeypatch)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "")
    res = client.get("/health/gemini")
    assert res.status_code == 503
    assert res.json() == {"status": "ng", "detail": "Gemini not configured"}


def _mock_engine(monkeypatch, *, connect_error=None, query_error=None):
    from unittest.mock import MagicMock

    from app.routers import health

    engine = MagicMock()
    cm = engine.connect.return_value
    conn = cm.__enter__.return_value
    if connect_error is not None:
        engine.connect.side_effect = connect_error
    if query_error is not None:
        conn.execute.side_effect = query_error
    else:
        conn.execute.return_value.scalar_one.return_value = 1
    monkeypatch.setattr(health, "get_health_engine", lambda: engine)
    return engine, cm, conn


def test_health_db_ok_with_select_1(monkeypatch):
    engine, cm, conn = _mock_engine(monkeypatch)
    res = client.get("/health/db")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "detail": "Database available"}
    assert str(conn.execute.call_args.args[0]) == "SELECT 1"
    cm.__exit__.assert_called_once()  # 接続は必ず返却される


def test_health_db_not_configured(monkeypatch):
    from app.routers import health

    monkeypatch.setattr(health, "get_health_engine", lambda: None)
    res = client.get("/health/db")
    assert res.status_code == 503
    assert res.json() == {"status": "ng", "detail": "Database unavailable"}


def test_health_db_connect_failure(monkeypatch, caplog):
    class OperationalError(Exception):
        pass

    _mock_engine(monkeypatch, connect_error=OperationalError(f"password={SECRET}"))
    with caplog.at_level("DEBUG"):
        res = client.get("/health/db")
    assert res.status_code == 503
    assert res.json() == {"status": "ng", "detail": "Database unavailable"}
    assert "OperationalError" not in res.text  # 例外型名も公開しない
    assert SECRET not in res.text and SECRET not in caplog.text
    assert "error_type=OperationalError" in caplog.text


def test_health_db_query_failure_releases_connection(monkeypatch, caplog):
    from sqlalchemy.exc import OperationalError

    error = OperationalError("SELECT 1", {"p": SECRET}, Exception(f"canceling statement {SECRET}"))
    _, cm, _ = _mock_engine(monkeypatch, query_error=error)
    with caplog.at_level("DEBUG"):
        res = client.get("/health/db")
    assert res.status_code == 503
    assert res.json() == {"status": "ng", "detail": "Database unavailable"}
    cm.__exit__.assert_called_once()
    assert SECRET not in res.text and SECRET not in caplog.text
    assert "category=database" in caplog.text


def test_health_db_does_not_expose_version(monkeypatch):
    """実際に接続できても、DB のバージョンなどは返さない（SQLite で確認）。"""
    from sqlalchemy import create_engine

    from app.routers import health

    monkeypatch.setattr(health, "get_health_engine", lambda: create_engine("sqlite://"))
    res = client.get("/health/db")
    assert res.json() == {"status": "ok", "detail": "Database available"}
    assert "SQLite" not in res.text and "PostgreSQL" not in res.text


def test_health_engine_limits(monkeypatch):
    """ヘルスチェック専用 Engine の上限（接続はしない）。業務用 Engine の設定は変えない。"""
    import sqlalchemy

    from app import db

    calls = []

    def spy(url, **kwargs):
        calls.append(kwargs)
        return sqlalchemy.create_engine(url, **kwargs)

    monkeypatch.setattr(db, "create_engine", spy)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@localhost:1/x")
    health_engine = db.get_health_engine()
    business_engine = db.get_engine()

    assert health_engine is not business_engine
    assert calls[0] == {
        "pool_size": 1,
        "max_overflow": 1,
        "pool_timeout": 2,
        "pool_pre_ping": True,
        "connect_args": {"connect_timeout": 3, "options": "-c statement_timeout=2000"},
    }
    assert calls[1] == {"pool_pre_ping": True, "pool_size": 5, "max_overflow": 2}


def test_health_db_connect_timeout_is_enforced_locally(monkeypatch):
    """応答しないローカルの TCP サーバーに対し、接続確立が有限時間で打ち切られ 503 になる。

    127.0.0.1 の一時ソケットだけを使い、外部には接続しない。
    """
    import socket
    import time

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)  # 接続は受け付けるが PostgreSQL のプロトコルには一切応答しない
    port = server.getsockname()[1]
    monkeypatch.setenv("DATABASE_URL", f"postgresql+psycopg://u:{SECRET}@127.0.0.1:{port}/x")
    try:
        started = time.monotonic()
        res = client.get("/health/db")
        elapsed = time.monotonic() - started
    finally:
        server.close()
    assert res.status_code == 503
    assert res.json() == {"status": "ng", "detail": "Database unavailable"}
    assert elapsed < 6  # connect_timeout=3 秒で打ち切られる
