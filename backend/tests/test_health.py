from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_root():
    assert client.get("/").status_code == 200


def test_health():
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"


def test_health_gemini_error_is_not_leaked(monkeypatch, caplog):
    """Gemini 失敗時、レスポンスには型名だけ返す。上流のメッセージはログにも出さない（BE01-02）。"""
    from google import genai

    from app.config import get_settings

    class Boom(Exception):
        code = 404
        status = "NOT_FOUND"
        message = "secret-detail"

    class FakeModels:
        def generate_content(self, **_):
            raise Boom("secret-detail")

    class FakeClient:
        def __init__(self, **_):
            self.models = FakeModels()

    get_settings.cache_clear()
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setattr(genai, "Client", FakeClient)
    try:
        with caplog.at_level("ERROR", logger="uvicorn.error"):
            res = client.get("/health/gemini")
    finally:
        get_settings.cache_clear()

    assert res.status_code == 503
    assert res.json() == {"status": "ng", "detail": "Boom"}
    assert "secret-detail" not in res.text
    assert "secret-detail" not in caplog.text
    assert "code=404" in caplog.text
    assert "status=NOT_FOUND" in caplog.text


def test_health_db_not_configured(monkeypatch):
    from app.routers import health

    monkeypatch.setattr(health, "get_engine", lambda: None)
    res = client.get("/health/db")
    assert res.status_code == 503
    assert res.json() == {"status": "ng", "detail": "DB is not configured"}


def test_health_db_ok_with_mock(monkeypatch):
    from unittest.mock import MagicMock

    from app.routers import health

    engine = MagicMock()
    conn = engine.connect.return_value.__enter__.return_value
    conn.execute.return_value.scalar_one.return_value = "PostgreSQL 16.4 (Debian), compiled by gcc"
    monkeypatch.setattr(health, "get_engine", lambda: engine)
    res = client.get("/health/db")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "detail": "PostgreSQL 16.4 (Debian)"}


def test_health_db_error_returns_type_name_only(monkeypatch):
    from unittest.mock import MagicMock

    from app.routers import health

    class OperationalError(Exception):
        pass

    engine = MagicMock()
    engine.connect.side_effect = OperationalError("password=SYNTH-SECRET-healthdb")
    monkeypatch.setattr(health, "get_engine", lambda: engine)
    res = client.get("/health/db")
    assert res.status_code == 503
    assert res.json() == {"status": "ng", "detail": "OperationalError"}
