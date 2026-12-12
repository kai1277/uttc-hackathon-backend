import uuid

from sqlalchemy import CheckConstraint, ForeignKey, SmallInteger, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._types import CreatedAt, UuidPk

# 1 商品あたりの画像の上限（sort_order 0〜4。0 がサムネイル）
MAX_ITEM_IMAGES = 5


class ItemImage(Base):
    """商品に紐付いた画像（docs/database-schema.md §5.4）。URL は保存しない。"""

    __tablename__ = "item_images"

    id: Mapped[UuidPk]
    item_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("items.id", ondelete="CASCADE"), nullable=False
    )
    # GCS のオブジェクト名（images/{uuid4}.{jpg|png|webp}）
    storage_key: Mapped[str] = mapped_column(String(255), nullable=False)
    sort_order: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    created_at: Mapped[CreatedAt]

    __table_args__ = (
        UniqueConstraint("storage_key"),  # uq_item_images_storage_key
        UniqueConstraint("item_id", "sort_order", name="uq_item_images_item_id_sort_order"),
        CheckConstraint(
            f"sort_order BETWEEN 0 AND {MAX_ITEM_IMAGES - 1}", name="sort_order_range"
        ),
    )
