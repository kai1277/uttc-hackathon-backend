"""FastAPI アプリの生成。Cloud Run / Docker は `uvicorn app.main:app` で起動する。"""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.errors import register_exception_handlers
from app.middleware import UnhandledExceptionMiddleware
from app.openapi import install_common_error_openapi
from app.routers import register_routers
from app.safe_logging import install_safe_log_filter


def create_app() -> FastAPI:
    install_safe_log_filter()

    app = FastAPI(title="次世代フリマアプリ API", version="0.1.0")

    # add_middleware は後に追加したものほど外側になる。
    # CORS を UnhandledExceptionMiddleware の外側に置き、想定外の 500 にも CORS ヘッダーを付ける。
    app.add_middleware(UnhandledExceptionMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in get_settings().cors_origins.split(",") if o.strip()],
        allow_origin_regex=r"https://.*\.vercel\.app",
        allow_methods=["*"],
        allow_headers=["*"],
    )

    register_exception_handlers(app)
    register_routers(app)
    install_common_error_openapi(app)

    @app.get("/")
    def root() -> dict:
        return {"name": "次世代フリマアプリ API", "docs": "/docs", "health": "/health"}

    return app


app = create_app()
