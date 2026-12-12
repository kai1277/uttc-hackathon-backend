from sqlalchemy import CheckConstraint, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._types import UuidPk


class Category(Base):
    """商品カテゴリ（docs/database-schema.md §5.2）。初期データは初期マイグレーションで投入する。"""

    __tablename__ = "categories"

    id: Mapped[UuidPk]
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    __table_args__ = (
        UniqueConstraint("name"),  # uq_categories_name
        CheckConstraint("sort_order >= 0", name="sort_order_non_negative"),
    )
