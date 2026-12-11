"""管理者用 Gemini 診断スクリプトのテスト。Gemini は常にモックし、実 API は呼ばない。"""

import pytest
from google import genai

from app.integrations import gemini
from scripts import check_gemini

SECRET = "SYNTH-SECRET-script-77aa"


@pytest.fixture(autouse=True)
def no_real_sdk(monkeypatch):
    """万一モック漏れがあっても実 API に届かないようにする。"""

    def boom(*_, **__):
        raise AssertionError("real Gemini SDK must not be used in tests")

    monkeypatch.setattr(genai, "Client", boom)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", f"proj-{SECRET}")
    monkeypatch.chdir("/")  # backend/.env を読ませない


def test_requires_explicit_flag(monkeypatch, capsys, configured):
    called = []
    monkeypatch.setattr(gemini.GeminiClient, "generate_text", lambda *a, **k: called.append(1))
    assert check_gemini.main([]) == check_gemini.EXIT_NOT_RUN
    assert called == []
    assert "--run-inference" in capsys.readouterr().out


def test_success(monkeypatch, capsys, configured):
    prompts = []

    def fake_generate(self, prompt, **_):
        prompts.append(prompt)
        assert self._settings.gemini_timeout_seconds == 30.0  # 既定のタイムアウトを維持
        return f"OK {SECRET}"

    monkeypatch.setattr(gemini.GeminiClient, "generate_text", fake_generate)
    assert check_gemini.main(["--run-inference"]) == check_gemini.EXIT_OK
    out = capsys.readouterr().out
    assert prompts == [check_gemini.PROMPT]
    assert "OK:" in out and "timeout_ms=30000" in out
    assert SECRET not in out  # 生成結果・プロジェクト ID は出さない


def test_failure_hides_upstream_detail(monkeypatch, capsys, configured):
    from google.genai import errors

    error = errors.ServerError(500, {"error": {"message": SECRET, "status": "INTERNAL"}})

    class FakeModels:
        def generate_content(self, **_):
            raise error

    class FakeClient:
        def __init__(self, **_):
            self.models = FakeModels()

    monkeypatch.setattr(gemini, "_create_genai_client", lambda *a: FakeClient())
    assert check_gemini.main(["--run-inference"]) == check_gemini.EXIT_FAILED
    captured = capsys.readouterr()
    assert "error_type=ServerError" in captured.out
    assert SECRET not in captured.out + captured.err


def test_empty_reply_is_failure(monkeypatch, configured):
    monkeypatch.setattr(gemini.GeminiClient, "generate_text", lambda *a, **k: "")
    assert check_gemini.main(["--run-inference"]) == check_gemini.EXIT_FAILED


def test_not_configured(monkeypatch, capsys):
    monkeypatch.chdir("/")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "")
    monkeypatch.setattr(gemini.GeminiClient, "generate_text", lambda *a, **k: pytest.fail())
    assert check_gemini.main(["--run-inference"]) == check_gemini.EXIT_NOT_RUN
    assert "not configured" in capsys.readouterr().out


def test_invalid_settings_are_not_printed(monkeypatch, capsys):
    monkeypatch.chdir("/")
    monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", f"bad-{SECRET}")
    assert check_gemini.main(["--run-inference"]) == check_gemini.EXIT_NOT_RUN
    assert SECRET not in capsys.readouterr().out


def test_not_exposed_over_http():
    from app.main import app

    paths = {getattr(r, "path", "") for r in app.routes}
    assert not any("check" in p or "diagnos" in p for p in paths)
    assert {"/health", "/health/db", "/health/gemini"} <= paths
