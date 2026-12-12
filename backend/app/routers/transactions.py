from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Response
from pydantic.json_schema import SkipJsonSchema

from app.dependencies.auth import CurrentUser
from app.dependencies.db import DbSession
from app.integrations.storage import ImageStorageDep
from app.models import TransactionStatus
from app.schemas.common import Pagination
from app.schemas.errors import error_responses
from app.schemas.transactions import PurchaseRequest, Transaction, TransactionPage
from app.services import transactions as service

router = APIRouter(tags=["transactions"])


@router.post(
    "/items/{item_id}/purchase",
    operation_id="purchase_item",
    status_code=201,
    responses={
        201: {
            "headers": {
                "Location": {
                    "description": "/api/transactions/{transaction_id}",
                    "schema": {"type": "string"},
                }
            }
        },
        **error_responses(401, 403, 404, 409, 503),
    },
)
def purchase_item(
    item_id: UUID,
    user: CurrentUser,
    db: DbSession,
    storage: ImageStorageDep,
    response: Response,
    body: PurchaseRequest | SkipJsonSchema[None] = None,
) -> Transaction:
    result = service.purchase_item(
        db, storage, user, item_id, body.expected_price if body else None
    )
    response.headers["Location"] = f"/api/transactions/{result.id}"
    return result


@router.get(
    "/transactions", operation_id="list_transactions", responses=error_responses(401, 403, 503)
)
def list_transactions(
    user: CurrentUser,
    db: DbSession,
    storage: ImageStorageDep,
    page: Pagination,
    role: Literal["buyer", "seller", "all"] = "all",
    status: TransactionStatus | SkipJsonSchema[None] = None,
    item_id: UUID | SkipJsonSchema[None] = None,
) -> TransactionPage:
    return service.list_transactions(db, storage, user, page, role, status, item_id)


@router.get(
    "/transactions/{transaction_id}",
    operation_id="get_transaction",
    responses=error_responses(401, 403, 404, 503),
)
def get_transaction(
    transaction_id: UUID, user: CurrentUser, db: DbSession, storage: ImageStorageDep
) -> Transaction:
    return service.get_transaction(db, storage, user, transaction_id)


@router.post(
    "/transactions/{transaction_id}/ship",
    operation_id="ship_transaction",
    responses=error_responses(401, 403, 404, 409, 503),
)
def ship_transaction(
    transaction_id: UUID, user: CurrentUser, db: DbSession, storage: ImageStorageDep
) -> Transaction:
    return service.transition(db, storage, user, transaction_id, TransactionStatus.SHIPPED)


@router.post(
    "/transactions/{transaction_id}/complete",
    operation_id="complete_transaction",
    responses=error_responses(401, 403, 404, 409, 503),
)
def complete_transaction(
    transaction_id: UUID, user: CurrentUser, db: DbSession, storage: ImageStorageDep
) -> Transaction:
    return service.transition(db, storage, user, transaction_id, TransactionStatus.COMPLETED)


@router.post(
    "/transactions/{transaction_id}/cancel",
    operation_id="cancel_transaction",
    responses=error_responses(401, 403, 404, 409, 503),
)
def cancel_transaction(
    transaction_id: UUID, user: CurrentUser, db: DbSession, storage: ImageStorageDep
) -> Transaction:
    return service.transition(db, storage, user, transaction_id, TransactionStatus.CANCELLED)
