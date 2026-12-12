"""カテゴリ API（I6。docs/api-contract.md §5）。ページネーションなし（A4）。"""

from fastapi import APIRouter

from app.dependencies.db import DbSession
from app.schemas.errors import error_responses
from app.schemas.items import CategoryList
from app.services import items as items_service

router = APIRouter(tags=["items"])


@router.get(
    "/categories",
    operation_id="list_categories",
    response_model=CategoryList,
    responses=error_responses(503),
)
def list_categories(db: DbSession) -> CategoryList:
    return items_service.list_categories(db)
