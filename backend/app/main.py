# レビュアーの皆さまへ:
#   申し訳ありません。現時点ではバックエンドは疎通確認用のエンドポイントのみです。
#   Python(FastAPI) → Cloud Run、DB → Cloud SQL(PostgreSQL)、Gemini API(Vertex AI) の
#   インフラ構成は整えてあり、/health, /health/db, /health/gemini で確認できます。
#   ユーザー認証・出品・購入・機械学習機能は Demo Day(12/12) までに必ず実装します。
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.routers import health

app = FastAPI(title="次世代フリマアプリ API", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in get_settings().cors_origins.split(",") if o.strip()],
    allow_origin_regex=r"https://.*\.vercel\.app",
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)


@app.get("/")
def root() -> dict:
    return {"name": "次世代フリマアプリ API", "docs": "/docs", "health": "/health"}
