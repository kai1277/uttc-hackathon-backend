from sqlalchemy import CheckConstraint, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._types import CreatedAt, UpdatedAt, UuidPk


class User(Base):
    """利用者（docs/database-schema.md §5.1）。firebase_uid は API で公開しない。"""

    __tablename__ = "users"

    id: Mapped[UuidPk]
    firebase_uid: Mapped[str] = mapped_column(String(128), nullable=False)
    display_name: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[UpdatedAt]

    __table_args__ = (
        UniqueConstraint("firebase_uid"),  # uq_users_firebase_uid
        CheckConstraint("char_length(btrim(display_name)) > 0", name="display_name_not_blank"),
    )
