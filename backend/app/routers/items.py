"""商品 API（I1〜I5・U5。docs/api-contract.md §4 U5・§5）。入出力の受け渡しのみ。"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response, status
from fastapi.exceptions import RequestValidationError

from app.dependencies.auth import CurrentUser, OptionalCurrentUser
from app.dependencies.db import DbSession
from app.integrations.storage import ImageStorageDep
from app.models import ItemCondition, ItemStatus
from app.repositories.items import ItemFilters
from app.schemas.common import Pagination, QueryPrice
from app.schemas.errors import error_responses
from app.schemas.items import ItemCreate, ItemDetail, ItemSort, ItemSummaryPage, ItemUpdate
from app.services import items as items_service

router = APIRouter(tags=["items"])

MAX_SEARCH_TERMS = 5


def _query_error(name: str) -> RequestValidationError:
    # loc はクエリパラメーター名だけ。入力値は返さない（errors.py のサニタイズを通る）
    return RequestValidationError([{"type": "value_error", "loc": ("query", name), "msg": ""}])


def _search_terms(q: str | None) -> tuple[str, ...]:
    if q is None:
        return ()
    terms = tuple(q.split())  # 全角スペース・タブも区切りとして扱う
    if not terms or len(terms) > MAX_SEARCH_TERMS:
        raise _query_error("q")
    return terms


@router.get(
    "/items",
    operation_id="search_items",
    response_model=ItemSummaryPage,
    responses=error_responses(503),
)
def search_items(
    db: DbSession,
    storage: ImageStorageDep,
    page: Pagination,
    q: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    category_id: UUID | None = None,
    condition: ItemCondition | None = None,
    min_price: Annotated[QueryPrice | None, Query()] = None,
    max_price: Annotated[QueryPrice | None, Query()] = None,
    sort: ItemSort = ItemSort.NEWEST,
) -> ItemSummaryPage:
    if min_price is not None and max_price is not None and min_price > max_price:
        raise _query_error("max_price")
    filters = ItemFilters(
        statuses=(ItemStatus.LISTED.value,),
        terms=_search_terms(q),
        category_id=category_id,
        condition=condition.value if condition is not None else None,
        min_price=min_price,
        max_price=max_price,
    )
    return items_service.search_items(db, storage, filters, sort.value, page)


@router.post(
    "/items",
    operation_id="create_item",
    status_code=status.HTTP_201_CREATED,
    response_model=ItemDetail,
    responses={
        201: {
            "headers": {
                "Location": {"description": "/api/items/{item_id}", "schema": {"type": "string"}}
            }
        },
        **error_responses(400, 401, 403, 503),
    },
)
def create_item(
    body: ItemCreate,
    user: CurrentUser,
    db: DbSession,
    storage: ImageStorageDep,
    response: Response,
) -> ItemDetail:
    detail = items_service.create_item(db, storage, user, body)
    response.headers["Location"] = f"/api/items/{detail.id}"
    return detail


@router.get(
    "/items/{item_id}",
    operation_id="get_item",
    response_model=ItemDetail,
    responses=error_responses(401, 403, 404, 503),
)
def get_item(
    item_id: UUID, viewer: OptionalCurrentUser, db: DbSession, storage: ImageStorageDep
) -> ItemDetail:
    return items_service.get_item(db, storage, viewer, item_id)


@router.patch(
    "/items/{item_id}",
    operation_id="update_item",
    response_model=ItemDetail,
    responses=error_responses(400, 401, 403, 404, 409, 503),
)
def update_item(
    item_id: UUID,
    body: ItemUpdate,
    user: CurrentUser,
    db: DbSession,
    storage: ImageStorageDep,
) -> ItemDetail:
    return items_service.update_item(db, storage, user, item_id, body)


@router.delete(
    "/items/{item_id}",
    operation_id="withdraw_item",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=error_responses(401, 403, 404, 409, 503),
)
def withdraw_item(item_id: UUID, user: CurrentUser, db: DbSession) -> Response:
    items_service.withdraw_item(db, user, item_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/users/{user_id}/items",
    operation_id="list_user_items",
    tags=["users"],
    response_model=ItemSummaryPage,
    responses=error_responses(401, 403, 404, 503),
)
def list_user_items(
    user_id: UUID,
    viewer: OptionalCurrentUser,
    db: DbSession,
    storage: ImageStorageDep,
    page: Pagination,
    status: ItemStatus | None = None,
) -> ItemSummaryPage:
    return items_service.list_user_items(db, storage, viewer, user_id, status, page)
