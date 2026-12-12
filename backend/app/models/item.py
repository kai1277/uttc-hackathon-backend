import uuid
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models._types import PRICE_RANGE_SQL, CreatedAt, UpdatedAt, UuidPk
from app.models.enums import ItemCondition, ItemStatus, sql_in

if TYPE_CHECKING:
    from app.models.category import Category
    from app.models.item_image import ItemImage
    from app.models.user import User


class Item(Base):
    """商品（docs/database-schema.md §5.3）。物理削除せず withdrawn で終了させる。"""

    __tablename__ = "items"

    id: Mapped[UuidPk]
    # 作成後は変更しない
    seller_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    category_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("categories.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(String(2000), nullable=False)
    brand: Mapped[str | None] = mapped_column(String(100), nullable=True)
    condition: Mapped[str] = mapped_column(String(20), nullable=False)
    price: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=ItemStatus.LISTED.value,
        server_default=text(f"'{ItemStatus.LISTED.value}'"),
    )
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[UpdatedAt]

    seller: Mapped["User"] = relationship()
    category: Mapped["Category"] = relationship()
    # 1〜5 枚。下限 1 枚はサービス層で保証する（§5.4）。差し替えは DELETE → flush → INSERT
    images: Mapped[list["ItemImage"]] = relationship(
        order_by="ItemImage.sort_order",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    __table_args__ = (
        CheckConstraint("char_length(btrim(name)) > 0", name="name_not_blank"),
        CheckConstraint("char_length(btrim(description)) > 0", name="description_not_blank"),
        CheckConstraint(
            "brand IS NULL OR char_length(btrim(brand)) > 0", name="brand_not_blank"
        ),
        CheckConstraint(sql_in("condition", ItemCondition), name="condition"),
        CheckConstraint(sql_in("status", ItemStatus), name="status"),
        CheckConstraint(PRICE_RANGE_SQL, name="price_range"),
        Index("ix_items_status_created_at", "status", "created_at"),
        Index("ix_items_category_id_status_created_at", "category_id", "status", "created_at"),
        Index("ix_items_status_price", "status", "price"),
        Index("ix_items_seller_id_created_at", "seller_id", "created_at"),
    )
