from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models import TransactionStatus
from app.schemas.common import (
    PAGE_LIMIT_DEFAULT,
    PAGE_LIMIT_MAX,
    PAGE_OFFSET_MAX,
    Price,
    UserPublic,
    UtcDatetime,
)


class PurchaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # 省略可、明示的な null は不可
    expected_price: Price = Field(default=None, json_schema_extra=lambda s: s.pop("default", None))


class TransactionRole(StrEnum):
    BUYER = "buyer"
    SELLER = "seller"


class TransactionItem(BaseModel):
    id: UUID
    name: str = Field(min_length=1, max_length=100)
    thumbnail_url: Annotated[str, Field(json_schema_extra={"format": "uri"})] | None


class Transaction(BaseModel):
    id: UUID
    item: TransactionItem
    buyer: UserPublic
    seller: UserPublic
    my_role: TransactionRole
    price: Price
    status: TransactionStatus
    created_at: UtcDatetime
    updated_at: UtcDatetime
    shipped_at: UtcDatetime | None
    completed_at: UtcDatetime | None
    cancelled_at: UtcDatetime | None


class TransactionPage(BaseModel):
    items: list[Transaction]
    total: int = Field(ge=0)
    limit: int = Field(ge=1, le=PAGE_LIMIT_MAX, json_schema_extra={"default": PAGE_LIMIT_DEFAULT})
    offset: int = Field(ge=0, le=PAGE_OFFSET_MAX, json_schema_extra={"default": 0})
