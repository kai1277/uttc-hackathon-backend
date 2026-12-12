"""add ai_usage_events

AI の利用回数・費用制限（AI-01-L）の利用履歴テーブル。
新しいテーブルとインデックスを追加するだけで、既存のテーブル・データは変更しない。

Revision ID: 6c8914c57fbb
Revises: 4f662c8e9ef3
Create Date: 2026-12-12 15:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "6c8914c57fbb"
down_revision: str | Sequence[str] | None = "4f662c8e9ef3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ai_usage_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_usage_events")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_ai_usage_events_user_id_users"),
            ondelete="RESTRICT",
        ),
    )
    # ユーザー単位の直近 60 秒・当日の件数
    op.create_index(
        op.f("ix_ai_usage_events_user_id_created_at"),
        "ai_usage_events",
        ["user_id", "created_at"],
    )
    # サービス全体の当日の件数
    op.create_index(
        op.f("ix_ai_usage_events_created_at"), "ai_usage_events", ["created_at"]
    )


def downgrade() -> None:
    # 利用履歴（このテーブルの行）だけが削除される。インデックスはテーブルとともに削除される
    op.drop_table("ai_usage_events")
