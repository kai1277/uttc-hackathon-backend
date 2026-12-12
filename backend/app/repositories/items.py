"""商品・商品画像の DB アクセス。commit しない（トランザクション境界は services）。"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import Select, delete, func, insert, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models import Item, ItemImage


@dataclass(frozen=True)
class ItemFilters:
    statuses: tuple[str, ...]
    seller_id: UUID | None = None
    terms: tuple[str, ...] = field(default_factory=tuple)
    category_id: UUID | None = None
    condition: str | None = None
    min_price: int | None = None
    max_price: int | None = None


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _filtered(filters: ItemFilters) -> Select:
    query = select(Item).where(Item.status.in_(filters.statuses))
    if filters.seller_id is not None:
        query = query.where(Item.seller_id == filters.seller_id)
    for term in filters.terms:
        pattern = f"%{_escape_like(term)}%"
        query = query.where(
            or_(
                Item.name.ilike(pattern, escape="\\"),
                Item.description.ilike(pattern, escape="\\"),
                Item.brand.ilike(pattern, escape="\\"),
            )
        )
    if filters.category_id is not None:
        query = query.where(Item.category_id == filters.category_id)
    if filters.condition is not None:
        query = query.where(Item.condition == filters.condition)
    if filters.min_price is not None:
        query = query.where(Item.price >= filters.min_price)
    if filters.max_price is not None:
        query = query.where(Item.price <= filters.max_price)
    return query


_ORDERS = {
    "newest": (),
    "price_asc": (Item.price.asc(),),
    "price_desc": (Item.price.desc(),),
}


def search(
    db: Session, filters: ItemFilters, sort: str, limit: int, offset: int
) -> tuple[list[Item], int]:
    """フィルター適用後の 1 ページ分と総件数。並び順は最後に created_at 降順・id 降順。"""
    base = _filtered(filters)
    total = db.scalar(select(func.count()).select_from(base.order_by(None).subquery())) or 0
    if offset >= total:
        return [], total
    query = (
        base.order_by(*_ORDERS[sort], Item.created_at.desc(), Item.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(db.scalars(query)), total


def thumbnail_keys(db: Session, item_ids: Sequence[UUID]) -> dict[UUID, str]:
    """各商品の先頭（sort_order 最小）の画像の storage_key。"""
    if not item_ids:
        return {}
    rows = db.execute(
        select(ItemImage.item_id, ItemImage.storage_key)
        .where(ItemImage.item_id.in_(item_ids))
        .order_by(ItemImage.item_id, ItemImage.sort_order)
    )
    result: dict[UUID, str] = {}
    for item_id, key in rows:
        result.setdefault(item_id, key)
    return result


def get_detail(db: Session, item_id: UUID) -> Item | None:
    """詳細表示用（カテゴリ・出品者・画像を読み込む）。"""
    query = (
        select(Item)
        .where(Item.id == item_id)
        .options(selectinload(Item.category), selectinload(Item.seller), selectinload(Item.images))
        .execution_options(populate_existing=True)  # 同じ Session での更新後も最新の値を読む
    )
    return db.scalars(query).one_or_none()


def get_for_update(db: Session, item_id: UUID) -> Item | None:
    """商品の行をロックして取得する（SELECT … FOR UPDATE。購入の条件付き UPDATE と直列化する）。

    同じ Session に古い状態の Item が残っていても、ロック取得後の最新の値で上書きする。
    """
    query = (
        select(Item)
        .where(Item.id == item_id)
        .with_for_update(of=Item)
        .execution_options(populate_existing=True)
    )
    return db.scalars(query).one_or_none()


def add(db: Session, item: Item) -> Item:
    db.add(item)
    db.flush()
    return item


def list_images(db: Session, item_id: UUID) -> list[ItemImage]:
    query = select(ItemImage).where(ItemImage.item_id == item_id).order_by(ItemImage.sort_order)
    return list(db.scalars(query))


def replace_images(db: Session, item_id: UUID, images: Sequence[tuple[UUID, str]]) -> None:
    """商品の画像を (id, storage_key) の順に置き換える。sort_order は 0 から振り直す。

    UNIQUE (item_id, sort_order)・UNIQUE (storage_key) と衝突しないよう、既存行を DELETE して
    flush してから INSERT する（docs/database-schema.md §5.4）。
    """
    db.execute(delete(ItemImage).where(ItemImage.item_id == item_id))
    db.flush()
    db.execute(
        insert(ItemImage),
        [
            {"id": image_id, "item_id": item_id, "storage_key": key, "sort_order": i}
            for i, (image_id, key) in enumerate(images)
        ],
    )
    db.flush()
