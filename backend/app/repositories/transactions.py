from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, contains_eager, joinedload

from app.models import Item, ItemImage, ItemStatus, Transaction, TransactionStatus


def reserve(db: Session, item_id: UUID, buyer_id: UUID) -> int | None:
    return db.execute(
        update(Item)
        .where(Item.id == item_id, Item.status == ItemStatus.LISTED, Item.seller_id != buyer_id)
        .values(status=ItemStatus.RESERVED, updated_at=func.now())
        .returning(Item.price)
    ).scalar_one_or_none()


def purchase_failure_item(db: Session, item_id: UUID):
    return db.execute(select(Item.status, Item.seller_id).where(Item.id == item_id)).one_or_none()


def create(db: Session, item_id: UUID, buyer_id: UUID, price: int) -> UUID:
    tx = Transaction(item_id=item_id, buyer_id=buyer_id, price=price)
    db.add(tx)
    db.flush()
    return tx.id


def _participant(user_id: UUID):
    return or_(Transaction.buyer_id == user_id, Item.seller_id == user_id)


def _details():
    return (
        select(Transaction, ItemImage.storage_key)
        .join(Transaction.item)
        .outerjoin(ItemImage, (ItemImage.item_id == Item.id) & (ItemImage.sort_order == 0))
        .options(
            contains_eager(Transaction.item).joinedload(Item.seller), joinedload(Transaction.buyer)
        )
        .execution_options(populate_existing=True)
    )


def get(db: Session, user_id: UUID, tx_id: UUID):
    return db.execute(
        _details().where(_participant(user_id), Transaction.id == tx_id)
    ).one_or_none()


def list_page(
    db: Session,
    user_id: UUID,
    role: str,
    status: TransactionStatus | None,
    item_id: UUID | None,
    limit: int,
    offset: int,
):
    conditions = [_participant(user_id)]
    if role == "buyer":
        conditions.append(Transaction.buyer_id == user_id)
    elif role == "seller":
        conditions.append(Item.seller_id == user_id)
    if status is not None:
        conditions.append(Transaction.status == status)
    if item_id is not None:
        conditions.append(Transaction.item_id == item_id)
    total = db.scalar(
        select(func.count()).select_from(Transaction).join(Transaction.item).where(*conditions)
    )
    rows = db.execute(
        _details()
        .where(*conditions)
        .order_by(Transaction.created_at.desc(), Transaction.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return rows, total


def participants(db: Session, user_id: UUID, tx_id: UUID):
    return db.execute(
        select(Transaction.item_id, Transaction.buyer_id, Item.seller_id)
        .join(Transaction.item)
        .where(Transaction.id == tx_id, _participant(user_id))
    ).one_or_none()


def lock_item(db: Session, item_id: UUID) -> None:
    db.execute(select(Item.id).where(Item.id == item_id).with_for_update()).scalar_one()


def transition(db: Session, tx_id: UUID, item_id: UUID, target: TransactionStatus) -> int:
    expected, timestamp = {
        TransactionStatus.SHIPPED: (TransactionStatus.PURCHASED, Transaction.shipped_at),
        TransactionStatus.COMPLETED: (TransactionStatus.SHIPPED, Transaction.completed_at),
        TransactionStatus.CANCELLED: (TransactionStatus.PURCHASED, Transaction.cancelled_at),
    }[target]
    return db.execute(
        update(Transaction)
        .where(
            Transaction.id == tx_id, Transaction.item_id == item_id, Transaction.status == expected
        )
        .values(
            {Transaction.status: target, timestamp: func.now(), Transaction.updated_at: func.now()}
        )
    ).rowcount


def release_reservation(db: Session, item_id: UUID, status: ItemStatus) -> int:
    return db.execute(
        update(Item)
        .where(Item.id == item_id, Item.status == ItemStatus.RESERVED)
        .values(status=status, updated_at=func.now())
    ).rowcount
