import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models._types import PRICE_RANGE_SQL, CreatedAt, UpdatedAt, UuidPk
from app.models.enums import TransactionStatus, sql_in

if TYPE_CHECKING:
    from app.models.item import Item
    from app.models.user import User

_ACTIVE_WHERE = f"status <> '{TransactionStatus.CANCELLED.value}'"


class Transaction(Base):
    """取引（docs/database-schema.md §5.5）。出品者は items.seller_id から JOIN で求める。

    状態と日時の組み合わせは CHECK で 4 通りに制限する（D5）。
    """

    __tablename__ = "transactions"

    id: Mapped[UuidPk]
    item_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("items.id", ondelete="RESTRICT"), nullable=False
    )
    buyer_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    # 購入時点の items.price をサーバーが複写する（クライアントの値は使わない）
    price: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=TransactionStatus.PURCHASED.value,
        server_default=text(f"'{TransactionStatus.PURCHASED.value}'"),
    )
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[UpdatedAt]
    shipped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    item: Mapped["Item"] = relationship()
    buyer: Mapped["User"] = relationship()

    __table_args__ = (
        CheckConstraint(sql_in("status", TransactionStatus), name="status"),
        CheckConstraint(PRICE_RANGE_SQL, name="price_range"),
        CheckConstraint(
            "(shipped_at IS NOT NULL) = (status IN ('shipped','completed'))", name="shipped_at"
        ),
        CheckConstraint(
            "(completed_at IS NOT NULL) = (status = 'completed')", name="completed_at"
        ),
        CheckConstraint(
            "(cancelled_at IS NOT NULL) = (status = 'cancelled')", name="cancelled_at"
        ),
        # 1 商品につき「キャンセル以外の取引」は最大 1 件（二重購入防止の最終防衛線）
        Index(
            "uq_transactions_item_id_active",
            "item_id",
            unique=True,
            postgresql_where=text(_ACTIVE_WHERE),
            sqlite_where=text(_ACTIVE_WHERE),
        ),
        Index("ix_transactions_item_id", "item_id"),
        Index("ix_transactions_buyer_id_created_at", "buyer_id", "created_at"),
    )
