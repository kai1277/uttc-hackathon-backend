from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.config import get_settings
from app.db import get_engine
from app.integrations.gemini import GeminiError, get_gemini_client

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
        reply = get_gemini_client().generate_text(
            "フリマアプリの開発者に一言だけ励ましの言葉をください（30文字以内）。"
        )
        return JSONResponse({"status": "ok", "detail": f"{settings.gemini_model}: {reply}"})
    except GeminiError as e:
        # 詳細は integrations.gemini がサーバーログに出す。公開レスポンスには例外の型名だけを返す。
        return JSONResponse({"status": "ng", "detail": e.cause_type}, status_code=503)
