import uuid

from sqlalchemy import ForeignKey, Index, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._types import CreatedAt, UuidPk


class AiUsageEvent(Base):
    """AI の利用履歴。利用枠を 1 回確保するごとに 1 行。

    利用回数の上限（ユーザーの直近 60 秒・ユーザーの UTC 当日・サービス全体の UTC 当日）は
    この表の件数で判定する。行の追加は app.services.ai_quota の排他制御の内側でだけ行う。
    created_at はロック取得後に確定した DB の時刻（clock_timestamp()）を明示して入れる。
    """

    __tablename__ = "ai_usage_events"

    id: Mapped[UuidPk]
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[CreatedAt]

    __table_args__ = (
        Index("ix_ai_usage_events_user_id_created_at", "user_id", "created_at"),
        Index("ix_ai_usage_events_created_at", "created_at"),
    )
