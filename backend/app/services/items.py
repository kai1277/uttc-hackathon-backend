"""商品のユースケース（I1〜I6・U5）。commit はここで行う。

閲覧権限（docs/api-contract.md §1.8・§2.1）:
- listed / reserved / sold は誰でも閲覧でき、画像の署名付き URL も発行する。
- withdrawn は出品者本人だけ。それ以外には存在しないものとして扱い（404）、URL も発行しない。
署名付き URL を発行する前に、必ず `_can_view` で現在の状態と閲覧者を確認する。

同時実行（docs/database-schema.md §7.6・§8）:
- 編集・取り消しは商品の行を SELECT … FOR UPDATE でロックしてから出品者・状態を確認する
  （購入の条件付き UPDATE と直列化される。ロック順序は items → 他のテーブル）。
- 画像の紐付けは `DELETE image_uploads … RETURNING` で処理権を取得する。
- 差し替えで外れた画像の GCS オブジェクトは、commit の成功を確認してから削除する。
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from app.integrations.storage import ImageStorage
from app.models import Item, ItemStatus, User
from app.repositories import categories as categories_repo
from app.repositories import images as images_repo
from app.repositories import items as items_repo
from app.repositories import users as users_repo
from app.safe_logging import classify_exception, logger
from app.schemas.common import PaginationParams, UserPublic
from app.schemas.items import (
    Category,
    CategoryList,
    ItemCreate,
    ItemDetail,
    ItemImage,
    ItemSummary,
    ItemSummaryPage,
    ItemUpdate,
)

PUBLIC_STATUSES = (ItemStatus.LISTED.value, ItemStatus.RESERVED.value, ItemStatus.SOLD.value)


def utcnow() -> datetime:
    return datetime.now(UTC)


def _can_view(item: Item, viewer_id: UUID | None) -> bool:
    if item.status in PUBLIC_STATUSES:
        return True
    return viewer_id is not None and item.seller_id == viewer_id


def _invalid_image() -> BadRequestError:
    return BadRequestError("使用できない画像が含まれています", code="invalid_image")


def _invalid_category() -> BadRequestError:
    return BadRequestError("カテゴリが見つかりません", code="invalid_category")


def _not_editable() -> ConflictError:
    return ConflictError("販売中の商品のみ変更できます", code="item_not_editable")


# ---------------------------------------------------------------------- レスポンスの組み立て


def _summary_page(
    db: Session,
    storage: ImageStorage,
    items: Sequence[Item],
    total: int,
    page: PaginationParams,
    viewer_id: UUID | None,
) -> ItemSummaryPage:
    visible = [item for item in items if _can_view(item, viewer_id)]
    keys = items_repo.thumbnail_keys(db, [item.id for item in visible])
    missing = [item for item in visible if item.id not in keys]
    if missing:
        # 画像 1 枚以上の不変条件に反するデータ（直接投入など）。一覧全体を失敗させず除外する
        logger.error("Item without images skipped in list: count=%s", len(missing))
        visible = [item for item in visible if item.id in keys]
    urls = storage.signed_urls(list(keys.values()))
    summaries = [
        ItemSummary(
            id=item.id,
            name=item.name,
            price=item.price,
            condition=item.condition,
            status=item.status,
            category_id=item.category_id,
            seller_id=item.seller_id,
            thumbnail_url=urls[keys[item.id]],
            created_at=item.created_at,
        )
        for item in visible
    ]
    return ItemSummaryPage(items=summaries, total=total, limit=page.limit, offset=page.offset)


def _detail(
    db: Session, storage: ImageStorage, item_id: UUID, viewer_id: UUID | None
) -> ItemDetail:
    item = items_repo.get_detail(db, item_id)
    if item is None or not _can_view(item, viewer_id):
        raise NotFoundError()
    urls = storage.signed_urls([image.storage_key for image in item.images])
    return ItemDetail(
        id=item.id,
        name=item.name,
        description=item.description,
        brand=item.brand,
        condition=item.condition,
        price=item.price,
        status=item.status,
        category=Category.model_validate(item.category),
        seller=UserPublic.model_validate(item.seller),
        images=[
            ItemImage(id=image.id, url=urls[image.storage_key], sort_order=image.sort_order)
            for image in item.images
        ],
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


# ---------------------------------------------------------------------- 参照


def list_categories(db: Session) -> CategoryList:
    return CategoryList(
        items=[Category.model_validate(c) for c in categories_repo.list_all(db)]
    )


def search_items(
    db: Session,
    storage: ImageStorage,
    filters: items_repo.ItemFilters,
    sort: str,
    page: PaginationParams,
) -> ItemSummaryPage:
    """I1: listed の商品だけを検索する（filters.statuses は呼び出し側で listed に固定）。"""
    items, total = items_repo.search(db, filters, sort, page.limit, page.offset)
    return _summary_page(db, storage, items, total, page, viewer_id=None)


def list_user_items(
    db: Session,
    storage: ImageStorage,
    viewer: User | None,
    user_id: UUID,
    status: ItemStatus | None,
    page: PaginationParams,
) -> ItemSummaryPage:
    """U5: 省略時は listed / reserved / sold。withdrawn は本人だけ（それ以外は 403）。"""
    if users_repo.get_by_id(db, user_id) is None:
        raise NotFoundError()
    viewer_id = viewer.id if viewer is not None else None
    if status == ItemStatus.WITHDRAWN and viewer_id != user_id:
        raise ForbiddenError()
    statuses = (status.value,) if status is not None else PUBLIC_STATUSES
    filters = items_repo.ItemFilters(statuses=statuses, seller_id=user_id)
    items, total = items_repo.search(db, filters, "newest", page.limit, page.offset)
    return _summary_page(db, storage, items, total, page, viewer_id)


def get_item(
    db: Session, storage: ImageStorage, viewer: User | None, item_id: UUID
) -> ItemDetail:
    return _detail(db, storage, item_id, viewer.id if viewer is not None else None)


# ---------------------------------------------------------------------- 更新


def create_item(db: Session, storage: ImageStorage, user: User, data: ItemCreate) -> ItemDetail:
    """I3（docs/database-schema.md §8.1）。

    商品の登録・画像の紐付け・未紐付け画像の削除を 1 トランザクションで行う。
    """
    if categories_repo.get(db, data.category_id) is None:
        raise _invalid_category()
    item = items_repo.add(
        db,
        Item(
            id=uuid.uuid4(),
            seller_id=user.id,
            category_id=data.category_id,
            name=data.name,
            description=data.description,
            brand=data.brand,
            condition=data.condition.value,
            price=data.price,
            status=ItemStatus.LISTED.value,
        ),
    )
    consumed = images_repo.consume(db, data.image_ids, user.id, utcnow())
    if len(consumed) != len(data.image_ids):
        raise _invalid_image()  # 例外 → get_db が rollback（画像は未紐付けのまま残る）
    items_repo.replace_images(
        db, item.id, [(uuid.uuid4(), consumed[image_id]) for image_id in data.image_ids]
    )
    # 署名に失敗した場合は commit せずに 503（出品されない）
    detail = _detail(db, storage, item.id, user.id)
    db.commit()
    return detail


def _lock_own_item(db: Session, user: User, item_id: UUID) -> Item:
    item = items_repo.get_for_update(db, item_id)
    if item is None:
        raise NotFoundError()
    if item.seller_id != user.id:
        if item.status == ItemStatus.WITHDRAWN:
            raise NotFoundError()  # 他人の withdrawn は存在を隠す
        raise ForbiddenError()
    return item


def update_item(
    db: Session, storage: ImageStorage, user: User, item_id: UUID, data: ItemUpdate
) -> ItemDetail:
    """I4（docs/database-schema.md §8.2）。出品者・listed のときだけ編集できる。"""
    item = _lock_own_item(db, user, item_id)
    if item.status != ItemStatus.LISTED:
        raise _not_editable()

    changes = data.model_dump(exclude_unset=True)
    image_ids: list[UUID] | None = changes.pop("image_ids", None)
    if "category_id" in changes and categories_repo.get(db, changes["category_id"]) is None:
        raise _invalid_category()

    removed_keys: list[str] = []
    if image_ids is not None:
        existing = {image.id: image.storage_key for image in items_repo.list_images(db, item.id)}
        upload_ids = [i for i in image_ids if i not in existing]
        consumed = images_repo.consume(db, upload_ids, user.id, utcnow())
        if len(consumed) != len(upload_ids):
            raise _invalid_image()
        resolved = [
            (i, existing[i]) if i in existing else (uuid.uuid4(), consumed[i]) for i in image_ids
        ]
        removed_keys = [key for i, key in existing.items() if i not in set(image_ids)]
        items_repo.replace_images(db, item.id, resolved)

    for name, value in changes.items():
        setattr(item, name, value.value if hasattr(value, "value") else value)
    if changes or image_ids is not None:
        item.updated_at = func.now()
        db.flush()

    detail = _detail(db, storage, item.id, user.id)
    db.commit()  # 例外（成否不明を含む）なら GCS は削除しない
    for key in removed_keys:
        try:
            storage.delete(key)
        except Exception as e:  # noqa: BLE001  孤立オブジェクトとして回収される
            logger.warning(
                "Removed image deletion failed: error_type=%s category=%s",
                type(e).__name__,
                classify_exception(e)["category"],
            )
    return detail


def withdraw_item(db: Session, user: User, item_id: UUID) -> None:
    """I5: listed → withdrawn（物理削除しない）。withdrawn なら何もしない（冪等）。画像は残す。"""
    item = _lock_own_item(db, user, item_id)
    if item.status == ItemStatus.WITHDRAWN:
        return
    if item.status != ItemStatus.LISTED:
        raise _not_editable()
    item.status = ItemStatus.WITHDRAWN.value
    item.updated_at = func.now()
    db.commit()
