"""initial business schema

業務 DB の初期マイグレーション（DB-01）。docs/database-schema.md §5 の 6 テーブルと、
カテゴリの初期データ（固定 UUID）を作成する。

- 制約名は app.db.NAMING_CONVENTION で生成される名前を op.f() で明示する（設計書と一致）。
- CHECK 制約・部分一意インデックスは autogenerate が検出しないため手書きしている。
  モデル（app/models/）と変更する場合は両方を揃えること。
- 値（Enum・価格の範囲等）はこの revision の時点の定義を固定で書く（app から import しない）。

Revision ID: 4f662c8e9ef3
Revises:
Create Date: 2026-12-12 09:26:00

"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4f662c8e9ef3"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 初期カテゴリ（docs/database-schema.md §5.2）。UUID は固定で、以後変更しない。
# レディース・メンズの UUID は docs/openapi.yaml の例と同じ値にしている（モックと実データの一致）。
INITIAL_CATEGORIES: list[tuple[str, str, int]] = [
    ("2f3a4b5c-6d7e-4f80-9a1b-2c3d4e5f6a7b", "レディース", 10),
    ("0b6f7c2e-1a2b-4c3d-8e4f-5a6b7c8d9e01", "メンズ", 20),
    ("50aef74f-f72f-421f-a75a-01c0e190fa15", "キッズ・ベビー", 30),
    ("a489d6eb-32ac-4b95-9032-37ee0dddb27a", "本・音楽・ゲーム", 40),
    ("1bead111-4d59-412d-b8ba-b68dfbb9888a", "ホビー・グッズ", 50),
    ("e76f9a16-3866-4901-8cbf-5c0ecde674fe", "家電・スマホ・カメラ", 60),
    ("a622acc4-ca77-4fec-917b-2ce7a256b5dd", "インテリア・生活雑貨", 70),
    ("b4b02ba0-ab19-406a-a367-d6fe7f63dc5a", "コスメ・美容", 80),
    ("72e67c9c-2e58-4016-9b2a-5515c4071364", "スポーツ・アウトドア", 90),
    ("f283b70d-2725-433c-8cf3-30c88a06e729", "ハンドメイド", 100),
    ("175b6daf-c238-4f48-b955-009986ff5926", "その他", 999),
]


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def _updated_at() -> sa.Column:
    return sa.Column(
        "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("firebase_uid", sa.String(length=128), nullable=False),
        sa.Column("display_name", sa.String(length=50), nullable=False),
        _created_at(),
        _updated_at(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("firebase_uid", name=op.f("uq_users_firebase_uid")),
        sa.CheckConstraint(
            "char_length(btrim(display_name)) > 0", name=op.f("ck_users_display_name_not_blank")
        ),
    )

    categories = op.create_table(
        "categories",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=50), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_categories")),
        sa.UniqueConstraint("name", name=op.f("uq_categories_name")),
        sa.CheckConstraint("sort_order >= 0", name=op.f("ck_categories_sort_order_non_negative")),
    )

    op.create_table(
        "items",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("seller_id", sa.Uuid(), nullable=False),
        sa.Column("category_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.String(length=2000), nullable=False),
        sa.Column("brand", sa.String(length=100), nullable=True),
        sa.Column("condition", sa.String(length=20), nullable=False),
        sa.Column("price", sa.Integer(), nullable=False),
        sa.Column(
            "status", sa.String(length=20), server_default=sa.text("'listed'"), nullable=False
        ),
        _created_at(),
        _updated_at(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_items")),
        sa.ForeignKeyConstraint(
            ["seller_id"], ["users.id"], name=op.f("fk_items_seller_id_users"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["categories.id"],
            name=op.f("fk_items_category_id_categories"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("char_length(btrim(name)) > 0", name=op.f("ck_items_name_not_blank")),
        sa.CheckConstraint(
            "char_length(btrim(description)) > 0", name=op.f("ck_items_description_not_blank")
        ),
        sa.CheckConstraint(
            "brand IS NULL OR char_length(btrim(brand)) > 0", name=op.f("ck_items_brand_not_blank")
        ),
        sa.CheckConstraint(
            "condition IN ('new','like_new','good','fair','poor','very_poor')",
            name=op.f("ck_items_condition"),
        ),
        sa.CheckConstraint(
            "status IN ('listed','reserved','sold','withdrawn')", name=op.f("ck_items_status")
        ),
        sa.CheckConstraint("price BETWEEN 1 AND 9999999", name=op.f("ck_items_price_range")),
    )
    op.create_index("ix_items_status_created_at", "items", ["status", "created_at"])
    op.create_index(
        "ix_items_category_id_status_created_at", "items", ["category_id", "status", "created_at"]
    )
    op.create_index("ix_items_status_price", "items", ["status", "price"])
    op.create_index("ix_items_seller_id_created_at", "items", ["seller_id", "created_at"])

    op.create_table(
        "item_images",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("storage_key", sa.String(length=255), nullable=False),
        sa.Column("sort_order", sa.SmallInteger(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_item_images")),
        sa.ForeignKeyConstraint(
            ["item_id"], ["items.id"], name=op.f("fk_item_images_item_id_items"), ondelete="CASCADE"
        ),
        sa.UniqueConstraint("storage_key", name=op.f("uq_item_images_storage_key")),
        sa.UniqueConstraint(
            "item_id", "sort_order", name=op.f("uq_item_images_item_id_sort_order")
        ),
        sa.CheckConstraint(
            "sort_order BETWEEN 0 AND 4", name=op.f("ck_item_images_sort_order_range")
        ),
    )

    op.create_table(
        "transactions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("buyer_id", sa.Uuid(), nullable=False),
        sa.Column("price", sa.Integer(), nullable=False),
        sa.Column(
            "status", sa.String(length=20), server_default=sa.text("'purchased'"), nullable=False
        ),
        _created_at(),
        _updated_at(),
        sa.Column("shipped_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transactions")),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_transactions_item_id_items"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["buyer_id"],
            ["users.id"],
            name=op.f("fk_transactions_buyer_id_users"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "status IN ('purchased','shipped','completed','cancelled')",
            name=op.f("ck_transactions_status"),
        ),
        sa.CheckConstraint("price BETWEEN 1 AND 9999999", name=op.f("ck_transactions_price_range")),
        sa.CheckConstraint(
            "(shipped_at IS NOT NULL) = (status IN ('shipped','completed'))",
            name=op.f("ck_transactions_shipped_at"),
        ),
        sa.CheckConstraint(
            "(completed_at IS NOT NULL) = (status = 'completed')",
            name=op.f("ck_transactions_completed_at"),
        ),
        sa.CheckConstraint(
            "(cancelled_at IS NOT NULL) = (status = 'cancelled')",
            name=op.f("ck_transactions_cancelled_at"),
        ),
    )
    # 1 商品につき「キャンセル以外の取引」は最大 1 件（二重購入防止の最終防衛線）
    op.create_index(
        "uq_transactions_item_id_active",
        "transactions",
        ["item_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'cancelled'"),
        sqlite_where=sa.text("status <> 'cancelled'"),
    )
    op.create_index("ix_transactions_item_id", "transactions", ["item_id"])
    op.create_index(
        "ix_transactions_buyer_id_created_at", "transactions", ["buyer_id", "created_at"]
    )

    op.create_table(
        "image_uploads",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("uploader_id", sa.Uuid(), nullable=False),
        sa.Column("storage_key", sa.String(length=255), nullable=False),
        sa.Column("content_type", sa.String(length=50), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        _created_at(),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_image_uploads")),
        sa.ForeignKeyConstraint(
            ["uploader_id"],
            ["users.id"],
            name=op.f("fk_image_uploads_uploader_id_users"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("storage_key", name=op.f("uq_image_uploads_storage_key")),
        sa.CheckConstraint(
            "content_type IN ('image/jpeg','image/png','image/webp')",
            name=op.f("ck_image_uploads_content_type"),
        ),
        sa.CheckConstraint(
            "size_bytes BETWEEN 1 AND 5242880", name=op.f("ck_image_uploads_size_bytes")
        ),
        sa.CheckConstraint(
            "expires_at > created_at", name=op.f("ck_image_uploads_expires_after_created")
        ),
    )
    op.create_index(
        "ix_image_uploads_uploader_id_expires_at", "image_uploads", ["uploader_id", "expires_at"]
    )
    op.create_index("ix_image_uploads_expires_at", "image_uploads", ["expires_at"])

    op.bulk_insert(
        categories,
        [
            {"id": uuid.UUID(cid), "name": name, "sort_order": order}
            for cid, name, order in INITIAL_CATEGORIES
        ],
    )


def downgrade() -> None:
    # 依存の逆順に削除する（インデックスはテーブルとともに削除される）。
    # categories の削除でカテゴリの初期データも削除される。
    op.drop_table("image_uploads")
    op.drop_table("transactions")
    op.drop_table("item_images")
    op.drop_table("items")
    op.drop_table("categories")
    op.drop_table("users")
