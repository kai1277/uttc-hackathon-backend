"""ルーター登録の共通基盤。

- ヘルスチェックはルート直下（/health, /health/db, /health/gemini）。パスは変更しない。
- 業務 API は api_router（/api 配下）に登録する。新しいルーターを追加するときは
  app/routers/<feature>.py を作成し、下の register_routers に 1 行追加する。
"""

from fastapi import APIRouter, FastAPI


from app.routers import ai, categories, health, images, items, transactions, users

API_PREFIX = "/api"


def register_routers(app: FastAPI) -> None:
    app.include_router(health.router)
    api_router = APIRouter(prefix=API_PREFIX)
    # 例: api_router.include_router(items.router)
    api_router.include_router(users.router)
    api_router.include_router(ai.router)
    api_router.include_router(items.router)
    api_router.include_router(categories.router)
    api_router.include_router(images.router)
    api_router.include_router(transactions.router)
    app.include_router(api_router)
