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
    """Gemini 失敗時、詳細はログにのみ出し、レスポンスには型名だけ返す。"""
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
    assert "secret-detail" in caplog.text
    assert "code=404" in caplog.text
