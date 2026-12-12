import uuid
from datetime import datetime, timedelta

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._types import CreatedAt, UuidPk
from app.models.enums import sql_in

# 保存後（再エンコード後）の形式とサイズの上限（docs/database-schema.md §5.6）
IMAGE_CONTENT_TYPES = ("image/jpeg", "image/png", "image/webp")
IMAGE_MAX_BYTES = 5 * 1024 * 1024  # 5,242,880
IMAGE_UPLOAD_TTL = timedelta(hours=24)


class ImageUpload(Base):
    """商品登録前の未紐付け画像（docs/database-schema.md §5.6）。

    状態は行の有無と expires_at で表す（状態列は持たない）。

    この行を `DELETE … RETURNING` で実際に削除できたトランザクションだけが、画像を紐付ける
    または GCS から削除する権利を持つ。
    """

    __tablename__ = "image_uploads"

    id: Mapped[UuidPk]
    uploader_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    storage_key: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(50), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[CreatedAt]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("storage_key"),  # uq_image_uploads_storage_key
        CheckConstraint(sql_in("content_type", IMAGE_CONTENT_TYPES), name="content_type"),
        CheckConstraint(f"size_bytes BETWEEN 1 AND {IMAGE_MAX_BYTES}", name="size_bytes"),
        CheckConstraint("expires_at > created_at", name="expires_after_created"),
        Index("ix_image_uploads_uploader_id_expires_at", "uploader_id", "expires_at"),
        Index("ix_image_uploads_expires_at", "expires_at"),
    )
