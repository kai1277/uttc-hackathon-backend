from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.errors import ConflictError, ForbiddenError, NotFoundError
from app.integrations.storage import ImageStorage
from app.models import ItemStatus, TransactionStatus, User
from app.repositories import transactions as repo
from app.schemas.common import PaginationParams
from app.schemas.transactions import Transaction, TransactionItem, TransactionPage


def _responses(storage: ImageStorage, user_id: UUID, rows) -> list[Transaction]:
    # 当事者に限定した検索結果から、現在も閲覧できる画像だけを署名する。
    keys = {
        tx.item_id: key
        for tx, key in rows
        if key and (tx.item.status != ItemStatus.WITHDRAWN or tx.item.seller_id == user_id)
    }
    urls = storage.signed_urls(list(keys.values())) if keys else {}
    return [
        Transaction(
            id=tx.id,
            item=TransactionItem(
                id=tx.item_id,
                name=tx.item.name,
                thumbnail_url=urls[keys[tx.item_id]] if tx.item_id in keys else None,
            ),
            buyer=tx.buyer,
            seller=tx.item.seller,
            my_role="buyer" if tx.buyer_id == user_id else "seller",
            price=tx.price,
            status=tx.status,
            created_at=tx.created_at,
            updated_at=tx.updated_at,
            shipped_at=tx.shipped_at,
            completed_at=tx.completed_at,
            cancelled_at=tx.cancelled_at,
        )
        for tx, _ in rows
    ]


def get_transaction(db: Session, storage: ImageStorage, user: User, tx_id: UUID) -> Transaction:
    row = repo.get(db, user.id, tx_id)
    if row is None:
        raise NotFoundError()
    return _responses(storage, user.id, [row])[0]


def list_transactions(
    db: Session,
    storage: ImageStorage,
    user: User,
    page: PaginationParams,
    role: str,
    status: TransactionStatus | None,
    item_id: UUID | None,
) -> TransactionPage:
    rows, total = repo.list_page(db, user.id, role, status, item_id, page.limit, page.offset)
    return TransactionPage(
        items=_responses(storage, user.id, rows), total=total, limit=page.limit, offset=page.offset
    )


def _unavailable() -> ConflictError:
    return ConflictError("この商品は購入できません", code="item_not_purchasable")


def purchase_item(
    db: Session, storage: ImageStorage, user: User, item_id: UUID, expected_price: int | None
) -> Transaction:
    price = repo.reserve(db, item_id, user.id)
    if price is None:
        item = repo.purchase_failure_item(db, item_id)
        if item is None or item.status == ItemStatus.WITHDRAWN:
            raise NotFoundError()
        if item.seller_id == user.id:
            raise ForbiddenError(
                "自分が出品した商品は購入できません", code="cannot_purchase_own_item"
            )
        raise _unavailable()
    if expected_price is not None and expected_price != price:
        raise ConflictError(
            "商品の価格が変更されました。最新の価格を確認してください", code="price_changed"
        )
    try:
        tx_id = repo.create(db, item_id, user.id, price)
    except IntegrityError as exc:
        diag = getattr(exc.orig, "diag", None)
        if getattr(diag, "constraint_name", None) == "uq_transactions_item_id_active":
            raise _unavailable() from None
        raise
    # 署名・レスポンス検証の失敗も get_db で rollback できるようにする。
    result = get_transaction(db, storage, user, tx_id)
    db.commit()
    return result


def transition(
    db: Session, storage: ImageStorage, user: User, tx_id: UUID, target: TransactionStatus
) -> Transaction:
    parties = repo.participants(db, user.id, tx_id)
    if parties is None:
        raise NotFoundError()
    if target == TransactionStatus.SHIPPED and user.id != parties.seller_id:
        raise ForbiddenError()
    if target == TransactionStatus.COMPLETED and user.id != parties.buyer_id:
        raise ForbiddenError()

    # 発送は取引行のみ。完了・キャンセルは必ず商品 → 取引の順にロック。
    item_status = {
        TransactionStatus.COMPLETED: ItemStatus.SOLD,
        TransactionStatus.CANCELLED: ItemStatus.LISTED,
    }.get(target)
    if item_status is not None:
        repo.lock_item(db, parties.item_id)
    if repo.transition(db, tx_id, parties.item_id, target) != 1:
        raise ConflictError("現在の取引状態では操作できません", code="invalid_transaction_status")
    if item_status is not None and repo.release_reservation(db, parties.item_id, item_status) != 1:
        raise RuntimeError("release_reservation")
    result = get_transaction(db, storage, user, tx_id)
    db.commit()
    return result
