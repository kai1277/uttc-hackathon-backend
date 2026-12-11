"""Gemini（Vertex AI）連携。Gemini の呼び出しはこのモジュールに集約する。

使い方（router）:

    from app.integrations.gemini import GeminiDep

    @router.post("/...")
    def endpoint(gemini: GeminiDep) -> ...:
        return some_service.run(gemini, ...)

テストでは `app.dependency_overrides[get_gemini_client] = lambda: FakeGemini()` で差し替える。
"""

from functools import lru_cache
from typing import Annotated, Any

from fastapi import Depends

from app.config import Settings, get_settings
from app.errors import ServiceUnavailableError
from app.safe_logging import classify_exception, logger


class GeminiError(ServiceUnavailableError):
    """Gemini を利用できないときの例外。API レスポンスでは 503 の共通エラーになる。

    cause_type には元の例外の型名だけを保持する（メッセージ等の詳細はログにのみ出す）。
    """

    code = "ai_unavailable"
    message = "AI 機能を現在利用できません。時間をおいて再度お試しください"

    def __init__(self, cause_type: str) -> None:
        super().__init__()
        self.cause_type = cause_type


class GeminiNotConfiguredError(GeminiError):
    def __init__(self) -> None:
        super().__init__("GeminiNotConfigured")


@lru_cache
def _create_genai_client(project: str, location: str, timeout_ms: int) -> Any:
    # google-genai の import は重いので初回利用時まで遅延させる
    from google import genai
    from google.genai import types

    # HttpOptions.timeout はミリ秒。SDK の自動リトライは既定で無効（retry_options=None）のまま
    return genai.Client(
        vertexai=True,
        project=project,
        location=location,
        http_options=types.HttpOptions(timeout=timeout_ms),
    )


def clear_client_cache() -> None:
    """テスト用: キャッシュ済みの genai.Client を破棄する。"""
    _create_genai_client.cache_clear()


class GeminiClient:
    """業務機能から使う Gemini の薄いラッパー。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def model(self) -> str:
        return self._settings.gemini_model

    @property
    def is_configured(self) -> bool:
        return bool(self._settings.google_cloud_project)

    def generate_text(self, prompt: str | list[Any], *, config: Any = None) -> str:
        """プロンプトからテキストを生成する。

        config には google.genai.types.GenerateContentConfig（JSON 出力指定など）を渡せる。
        失敗時（タイムアウトを含む）は GeminiError（503 / ai_unavailable）を送出する。
        タイムアウトは settings.gemini_timeout_seconds。自動リトライはしない。
        """
        settings = self._settings
        if not settings.google_cloud_project:
            raise GeminiNotConfiguredError()
        try:
            client = _create_genai_client(
                settings.google_cloud_project,
                settings.google_cloud_location,
                timeout_ms(settings),
            )
            res = client.models.generate_content(
                model=settings.gemini_model, contents=prompt, config=config
            )
            return (res.text or "").strip()
        except Exception as e:  # noqa: BLE001
            # 上流の例外メッセージ・レスポンス本文はログにも出さない（型名・分類・ステータスのみ）
            fields = classify_exception(e)
            logger.error(
                "Gemini request failed: operation=generate_content model=%s location=%s "
                "timeout_ms=%s error_type=%s category=%s code=%s status=%s",
                settings.gemini_model,
                settings.google_cloud_location,
                timeout_ms(settings),
                fields["error_type"],
                fields["category"],
                fields.get("upstream_code"),
                fields.get("upstream_status"),
            )
            raise GeminiError(type(e).__name__) from None


def timeout_ms(settings: Settings) -> int:
    # SDK の timeout はミリ秒の整数。0 は「タイムアウトなし」扱いになるので必ず 1 以上にする
    return max(1, round(settings.gemini_timeout_seconds * 1000))


def get_gemini_client() -> GeminiClient:
    return GeminiClient(get_settings())


GeminiDep = Annotated[GeminiClient, Depends(get_gemini_client)]
