"""公開ヘルスチェック。

内部構成・設定値・例外の詳細は返さない。
- /health/db: 実際に DB へ接続して SELECT 1 を実行する（専用 Engine、各処理に上限あり）。
- /health/gemini: 設定の有無だけを確認する。推論・SDK の初期化・認証などの通信は一切行わない。
  実推論による疎通確認は管理者用スクリプト（scripts/check_gemini.py）で行う。
"""

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.config import get_settings
from app.db import get_health_engine
from app.safe_logging import classify_exception, logger

router = APIRouter(prefix="/health", tags=["health"])

DB_AVAILABLE = {"status": "ok", "detail": "Database available"}
DB_UNAVAILABLE = {"status": "ng", "detail": "Database unavailable"}
GEMINI_CONFIGURED = {"status": "ok", "detail": "Gemini configured"}
GEMINI_NOT_CONFIGURED = {"status": "ng", "detail": "Gemini not configured"}


@router.get("")
def health() -> dict:
    return {"status": "ok", "detail": "FastAPI on Cloud Run is running"}


@router.get("/db")
def health_db() -> JSONResponse:
    engine = get_health_engine()
    if engine is None:
        return JSONResponse(DB_UNAVAILABLE, status_code=503)
    try:
        # with を抜けると接続はプールに返却され、未終了のトランザクションは rollback される
        with engine.connect() as conn:
            conn.execute(text("SELECT 1")).scalar_one()
        return JSONResponse(DB_AVAILABLE)
    except Exception as e:  # noqa: BLE001
        fields = classify_exception(e)
        logger.warning(
            "DB health check failed: error_type=%s category=%s sqlstate=%s",
            fields["error_type"],
            fields["category"],
            fields.get("sqlstate"),
        )
        return JSONResponse(DB_UNAVAILABLE, status_code=503)


@router.get("/gemini")
def health_gemini() -> JSONResponse:
    settings = get_settings()
    configured = all(
        (settings.google_cloud_project, settings.google_cloud_location, settings.gemini_model)
    )
    if not configured:
        return JSONResponse(GEMINI_NOT_CONFIGURED, status_code=503)
    return JSONResponse(GEMINI_CONFIGURED)
