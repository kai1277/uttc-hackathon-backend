import pytest
from fastapi.testclient import TestClient
from google import genai

from app.config import Settings
from app.integrations.gemini import (
    GeminiClient,
    GeminiDep,
    GeminiError,
    GeminiNotConfiguredError,
    get_gemini_client,
)
from app.main import app, create_app


class FakeResponse:
    def __init__(self, text):
        self.text = text


def fake_genai_client(calls: list, *, error: Exception | None = None, text: str = " hi "):
    class FakeModels:
        def generate_content(self, **kwargs):
            calls.append(kwargs)
            if error is not None:
                raise error
            return FakeResponse(text)

    class FakeClient:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            self.models = FakeModels()

    return FakeClient


def test_generate_text_success(monkeypatch):
    calls: list = []
    monkeypatch.setattr(genai, "Client", fake_genai_client(calls))
    client = GeminiClient(Settings(google_cloud_project="p", gemini_model="m"))

    assert client.generate_text("prompt") == "hi"
    http_options = calls[0].pop("http_options")
    assert calls[0] == {"vertexai": True, "project": "p", "location": "global"}
    assert http_options.timeout == 30_000  # ミリ秒
    assert http_options.retry_options is None  # 自動リトライは導入しない
    assert calls[1]["model"] == "m"
    assert calls[1]["contents"] == "prompt"


def test_genai_client_is_reused(monkeypatch):
    calls: list = []
    monkeypatch.setattr(genai, "Client", fake_genai_client(calls))
    client = GeminiClient(Settings(google_cloud_project="p"))
    client.generate_text("a")
    client.generate_text("b")
    assert sum(1 for c in calls if "vertexai" in c) == 1


def test_generate_text_not_configured():
    client = GeminiClient(Settings(google_cloud_project=None))
    assert client.is_configured is False
    with pytest.raises(GeminiNotConfiguredError):
        client.generate_text("prompt")


def test_generate_text_wraps_error_without_logging_detail(monkeypatch, caplog):
    class Boom(Exception):
        code = 429
        message = "secret-detail"

    monkeypatch.setattr(genai, "Client", fake_genai_client([], error=Boom("secret-detail")))
    client = GeminiClient(Settings(google_cloud_project="p"))

    with caplog.at_level("ERROR", logger="uvicorn.error"):
        with pytest.raises(GeminiError) as exc_info:
            client.generate_text("prompt")

    assert exc_info.value.cause_type == "Boom"
    assert exc_info.value.status_code == 503
    assert "secret-detail" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert "secret-detail" not in caplog.text
    assert "error_type=Boom" in caplog.text
    assert "code=429" in caplog.text


def test_dependency_can_be_overridden_in_business_api():
    """業務 API のテストでは dependency_overrides で Gemini を差し替える。"""

    class FakeGemini:
        def __init__(self, error: bool):
            self.error = error

        def generate_text(self, prompt, **_):
            if self.error:
                raise GeminiError("Boom")
            return f"generated: {prompt}"

    test_app = create_app()

    @test_app.post("/test/describe")
    def describe(gemini: GeminiDep) -> dict:
        return {"text": gemini.generate_text("item")}

    client = TestClient(test_app)
    test_app.dependency_overrides[get_gemini_client] = lambda: FakeGemini(error=False)
    assert client.post("/test/describe").json() == {"text": "generated: item"}

    test_app.dependency_overrides[get_gemini_client] = lambda: FakeGemini(error=True)
    res = client.post("/test/describe")
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "ai_unavailable"
    assert "Boom" not in res.text


def test_health_gemini_success(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")
    monkeypatch.setattr(genai, "Client", fake_genai_client([], text=" がんばって "))

    res = TestClient(app).get("/health/gemini")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "detail": "test-model: がんばって"}


def test_health_gemini_not_configured(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "")
    res = TestClient(app).get("/health/gemini")
    assert res.status_code == 503
    assert res.json() == {"status": "ng", "detail": "GOOGLE_CLOUD_PROJECT is not configured"}


def test_timeout_is_configurable(monkeypatch):
    calls: list = []
    monkeypatch.setattr(genai, "Client", fake_genai_client(calls))
    monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", "12.5")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "p")
    from app.config import get_settings

    get_gemini_client().generate_text("x")
    assert get_settings().gemini_timeout_seconds == 12.5
    assert calls[0]["http_options"].timeout == 12_500


@pytest.mark.parametrize("value", ["0", "-1", "0.0009", "300.0001", "301"])
def test_timeout_must_be_finite_and_positive(value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(gemini_timeout_seconds=value)


def test_timeout_becomes_safe_503(monkeypatch, caplog):
    import httpx

    secret = "SYNTH-SECRET-gemini-timeout-7f3a"
    monkeypatch.setattr(
        genai, "Client", fake_genai_client([], error=httpx.ReadTimeout(secret))
    )
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "p")

    test_app = create_app()

    @test_app.post("/test/describe")
    def describe(gemini: GeminiDep) -> dict:
        return {"text": gemini.generate_text("item")}

    with caplog.at_level("DEBUG"):
        res = TestClient(test_app).post("/test/describe")
        health = TestClient(app).get("/health/gemini")

    assert res.status_code == 503
    assert res.json()["error"] == {
        "code": "ai_unavailable",
        "message": GeminiError.message,
        "details": None,
    }
    # 既存のヘルスチェック契約: {"status": "ng", "detail": <例外の型名>}
    assert health.status_code == 503
    assert health.json() == {"status": "ng", "detail": "ReadTimeout"}
    assert "category=timeout" in caplog.text
    for text in (res.text, health.text, caplog.text):
        assert secret not in text


def test_sdk_api_error_is_not_leaked(monkeypatch, caplog):
    from google.genai import errors

    secret = "SYNTH-SECRET-gemini-sdk-91bd"
    error = errors.ServerError(
        500, {"error": {"code": 500, "message": secret, "status": "INTERNAL"}}
    )
    monkeypatch.setattr(genai, "Client", fake_genai_client([], error=error))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "p")

    with caplog.at_level("DEBUG"):
        res = TestClient(app).get("/health/gemini")

    assert res.json() == {"status": "ng", "detail": "ServerError"}
    assert "code=500" in caplog.text and "status=INTERNAL" in caplog.text
    assert secret not in res.text
    assert secret not in caplog.text


@pytest.mark.parametrize("status", ["SYNTHSECRET9X7Q2", "synthsecret9x7q2", ["NOT_FOUND"]])
def test_unknown_upstream_status_is_not_logged(monkeypatch, caplog, status):
    """BE01-R1-03: 上流の status は既知の列挙値だけを記録する（英数字だけの秘密値も出さない）。"""

    class UpstreamError(Exception):
        code = 400

    error = UpstreamError()
    error.status = status
    monkeypatch.setattr(genai, "Client", fake_genai_client([], error=error))
    client = GeminiClient(Settings(google_cloud_project="p"))

    with caplog.at_level("DEBUG"):
        with pytest.raises(GeminiError):
            client.generate_text("prompt")

    assert "code=400" in caplog.text
    assert "status=None" in caplog.text
    assert "SYNTHSECRET9X7Q2" not in caplog.text.upper()


def test_sdk_client_error_with_alnum_secret_status(monkeypatch, caplog):
    from google.genai import errors

    secret = "SYNTHSECRET4K2M"
    error = errors.ClientError(400, {"error": {"code": 400, "message": "m", "status": secret}})
    monkeypatch.setattr(genai, "Client", fake_genai_client([], error=error))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "p")
    with caplog.at_level("DEBUG"):
        res = TestClient(app).get("/health/gemini")
    assert res.json() == {"status": "ng", "detail": "ClientError"}
    assert secret not in caplog.text and secret not in res.text


@pytest.mark.parametrize(
    ("seconds", "expected_ms"),
    [(0.001, 1), (0.0014, 1), (0.0016, 2), (1, 1_000), (30, 30_000), (300, 300_000)],
)
def test_timeout_boundaries_are_at_least_1ms(seconds, expected_ms):
    from app.integrations.gemini import timeout_ms

    assert timeout_ms(Settings(gemini_timeout_seconds=seconds)) == expected_ms


def test_default_timeout_is_30_seconds(monkeypatch):
    monkeypatch.delenv("GEMINI_TIMEOUT_SECONDS", raising=False)
    monkeypatch.chdir("/")  # backend/.env を読ませない
    assert Settings().gemini_timeout_seconds == 30.0
