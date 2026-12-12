"""商品 API のスキーマ（docs/openapi.yaml の Category / ItemImage / ItemSummary / ItemDetail /
ItemCreate / ItemUpdate / ItemSummaryPage / CategoryList）。

クラス名は openapi.yaml のコンポーネント名と一致させる。ORM はそのまま返さない。
"""

from enum import StrEnum
from typing import Annotated, Any
from uuid import UUID

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field

from app.models.enums import ItemCondition, ItemStatus
from app.models.item_image import MAX_ITEM_IMAGES
from app.schemas.common import Price, UserPublic, UtcDatetime


def _strip(value: Any) -> Any:
    # str.strip() は全角スペース・タブ・改行も除去する。文字列以外はそのまま型検証に回す
    return value.strip() if isinstance(value, str) else value


def _strip_or_none(value: Any) -> Any:
    if isinstance(value, str):
        value = value.strip()
        return value or None  # 空文字（空白のみを含む）は null に正規化
    return value


def _unique(values: list[UUID]) -> list[UUID]:
    if len(set(values)) != len(values):
        raise ValueError("duplicate image ids")  # 422 value_error（入力値は返さない）
    return values


def _unique_items(schema: dict[str, Any]) -> None:
    schema["uniqueItems"] = True


def _drop_default(schema: dict[str, Any]) -> None:
    # 省略可能だが null は不可。OpenAPI に "default": null を出さない
    schema.pop("default", None)


def _drop_default_unique(schema: dict[str, Any]) -> None:
    _drop_default(schema)
    _unique_items(schema)


ItemName = Annotated[str, Field(min_length=1, max_length=100), BeforeValidator(_strip)]
ItemDescription = Annotated[str, Field(min_length=1, max_length=2000), BeforeValidator(_strip)]
Brand = Annotated[str | None, Field(max_length=100), BeforeValidator(_strip_or_none)]
ImageIds = Annotated[
    list[UUID],
    Field(min_length=1, max_length=MAX_ITEM_IMAGES, json_schema_extra=_unique_items),
    AfterValidator(_unique),
]


class ItemSort(StrEnum):
    NEWEST = "newest"
    PRICE_ASC = "price_asc"
    PRICE_DESC = "price_desc"


class Category(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str = Field(min_length=1, max_length=50)
    sort_order: int = Field(ge=0)


class CategoryList(BaseModel):
    items: list[Category]


class ItemImage(BaseModel):
    id: UUID
    url: str
    sort_order: int = Field(ge=0, le=MAX_ITEM_IMAGES - 1)


class ItemSummary(BaseModel):
    id: UUID
    name: str
    price: int
    condition: ItemCondition
    status: ItemStatus
    category_id: UUID
    seller_id: UUID
    thumbnail_url: str
    created_at: UtcDatetime


class ItemSummaryPage(BaseModel):
    items: list[ItemSummary]
    total: int = Field(ge=0)
    limit: int
    offset: int


class ItemDetail(BaseModel):
    id: UUID
    name: str
    description: str
    brand: str | None
    condition: ItemCondition
    price: int
    status: ItemStatus
    category: Category
    seller: UserPublic
    images: list[ItemImage]
    created_at: UtcDatetime
    updated_at: UtcDatetime


class ItemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ItemName
    description: ItemDescription
    brand: Brand = None
    condition: ItemCondition
    price: Price
    category_id: UUID
    image_ids: ImageIds


class ItemUpdate(BaseModel):
    """すべて任意。省略は「変更しない」。brand だけ null で削除でき、それ以外の null は 422。

    status・seller_id 等は extra="forbid" で 422。
    """

    model_config = ConfigDict(extra="forbid")

    name: ItemName = Field(default=None, json_schema_extra=_drop_default)
    description: ItemDescription = Field(default=None, json_schema_extra=_drop_default)
    brand: Brand = Field(default=None, json_schema_extra=_drop_default)
    condition: ItemCondition = Field(default=None, json_schema_extra=_drop_default)
    price: Price = Field(default=None, json_schema_extra=_drop_default)
    category_id: UUID = Field(default=None, json_schema_extra=_drop_default)
    image_ids: ImageIds = Field(default=None, json_schema_extra=_drop_default_unique)
