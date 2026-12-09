import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.config import get_settings
from app.db import get_engine

# uvicorn が設定済みのロガーを使い、Cloud Run のログ（stderr）に確実に出す
logger = logging.getLogger("uvicorn.error")

router = APIRouter(prefix="/health", tags=["health"])


@router.get("")
def health() -> dict:
    return {"status": "ok", "detail": "FastAPI on Cloud Run is running"}


@router.get("/db")
def health_db() -> JSONResponse:
    engine = get_engine()
    if engine is None:
        return JSONResponse({"status": "ng", "detail": "DB is not configured"}, status_code=503)
    try:
        with engine.connect() as conn:
            version = conn.execute(text("SELECT version()")).scalar_one()
        return JSONResponse({"status": "ok", "detail": version.split(",")[0]})
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"status": "ng", "detail": type(e).__name__}, status_code=503)


@router.get("/gemini")
def health_gemini() -> JSONResponse:
    settings = get_settings()
    if not settings.google_cloud_project:
        return JSONResponse(
            {"status": "ng", "detail": "GOOGLE_CLOUD_PROJECT is not configured"}, status_code=503
        )
    try:
        from google import genai

        client = genai.Client(
            vertexai=True,
            project=settings.google_cloud_project,
            location=settings.google_cloud_location,
        )
        res = client.models.generate_content(
            model=settings.gemini_model,
            contents="フリマアプリの開発者に一言だけ励ましの言葉をください（30文字以内）。",
        )
        detail = f"{settings.gemini_model}: {(res.text or '').strip()}"
        return JSONResponse({"status": "ok", "detail": detail})
    except Exception as e:  # noqa: BLE001
        # 詳細（HTTPステータス・エラーメッセージ・スタックトレース）は内部ログにのみ出す。
        # 公開レスポンスには例外の型名だけを返す。
        logger.exception(
            "Gemini health check failed: model=%s location=%s error=%s "
            "code=%s status=%s message=%s",
            settings.gemini_model,
            settings.google_cloud_location,
            type(e).__name__,
            getattr(e, "code", None),
            getattr(e, "status", None),
            getattr(e, "message", None),
        )
        return JSONResponse({"status": "ng", "detail": type(e).__name__}, status_code=503)
