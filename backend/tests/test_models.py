"""ORM モデル・Enum・初期マイグレーションの静的な検証（DB に接続しない）。

実 PostgreSQL での検証は tests/test_migration_postgres.py。
"""

import importlib.util
import re
import uuid
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint, Index, UniqueConstraint
from sqlalchemy.orm import configure_mappers

import app.models  # noqa: F401
from app.db import Base
from app.models import ItemCondition, ItemStatus, TransactionStatus

BACKEND = Path(__file__).resolve().parents[1]

TABLES = {
    "users",
    "categories",
    "items",
    "item_images",
    "transactions",
    "image_uploads",
    "ai_usage_events",
}

# docs/database-schema.md §5 の DDL に記載された制約名・インデックス名（生成後の名前）
EXPECTED_CHECKS = {
    "ck_users_display_name_not_blank",
    "ck_categories_sort_order_non_negative",
    "ck_items_name_not_blank",
    "ck_items_description_not_blank",
    "ck_items_brand_not_blank",
    "ck_items_condition",
    "ck_items_status",
    "ck_items_price_range",
    "ck_item_images_sort_order_range",
    "ck_transactions_status",
    "ck_transactions_price_range",
    "ck_transactions_shipped_at",
    "ck_transactions_completed_at",
    "ck_transactions_cancelled_at",
    "ck_image_uploads_content_type",
    "ck_image_uploads_size_bytes",
    "ck_image_uploads_expires_after_created",
}
EXPECTED_UNIQUES = {
    "uq_users_firebase_uid",
    "uq_categories_name",
    "uq_item_images_storage_key",
    "uq_item_images_item_id_sort_order",
    "uq_image_uploads_storage_key",
}
EXPECTED_INDEXES = {
    "ix_items_status_created_at",
    "ix_items_category_id_status_created_at",
    "ix_items_status_price",
    "ix_items_seller_id_created_at",
    "uq_transactions_item_id_active",
    "ix_transactions_item_id",
    "ix_transactions_buyer_id_created_at",
    "ix_image_uploads_uploader_id_expires_at",
    "ix_image_uploads_expires_at",
    "ix_ai_usage_events_user_id_created_at",
    "ix_ai_usage_events_created_at",
}
# 外部キー: (テーブル, 列) → (参照先テーブル, ON DELETE)（§4）
EXPECTED_FKS = {
    ("items", "seller_id"): ("users", "RESTRICT"),
    ("items", "category_id"): ("categories", "RESTRICT"),
    ("item_images", "item_id"): ("items", "CASCADE"),
    ("transactions", "item_id"): ("items", "RESTRICT"),
    ("transactions", "buyer_id"): ("users", "RESTRICT"),
    ("image_uploads", "uploader_id"): ("users", "CASCADE"),
    ("ai_usage_events", "user_id"): ("users", "RESTRICT"),
}
# §5.2 の初期カテゴリ（sort_order, name）
EXPECTED_CATEGORIES = [
    (10, "レディース"),
    (20, "メンズ"),
    (30, "キッズ・ベビー"),
    (40, "本・音楽・ゲーム"),
    (50, "ホビー・グッズ"),
    (60, "家電・スマホ・カメラ"),
    (70, "インテリア・生活雑貨"),
    (80, "コスメ・美容"),
    (90, "スポーツ・アウトドア"),
    (100, "ハンドメイド"),
    (999, "その他"),
]


def _constraints(kind):
    return {
        c.name
        for t in Base.metadata.tables.values()
        for c in t.constraints
        if isinstance(c, kind)
    }


def _script() -> ScriptDirectory:
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    cfg.set_main_option("path_separator", "os")
    return ScriptDirectory.from_config(cfg)


def _initial_migration():
    script = _script()
    (base,) = script.get_bases()
    rev = script.get_revision(base)
    spec = importlib.util.spec_from_file_location("initial_migration", rev.path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, Path(rev.path).read_text()


def test_mappers_configure():
    configure_mappers()


def test_tables_are_registered():
    assert set(Base.metadata.tables) == TABLES


def test_constraint_and_index_names_match_design():
    assert _constraints(CheckConstraint) == EXPECTED_CHECKS
    assert _constraints(UniqueConstraint) == EXPECTED_UNIQUES
    indexes = {i.name for t in Base.metadata.tables.values() for i in t.indexes}
    assert indexes == EXPECTED_INDEXES
    for table in Base.metadata.tables.values():
        assert table.primary_key.name == f"pk_{table.name}"


def test_foreign_keys_and_ondelete():
    fks = {
        (t.name, fk.parent.name): (fk.column.table.name, fk.ondelete)
        for t in Base.metadata.tables.values()
        for fk in t.foreign_keys
    }
    assert fks == EXPECTED_FKS


def test_partial_unique_index_on_active_transactions():
    index = next(
        i
        for i in Base.metadata.tables["transactions"].indexes
        if i.name == "uq_transactions_item_id_active"
    )
    assert isinstance(index, Index) and index.unique
    assert str(index.dialect_options["postgresql"]["where"]) == "status <> 'cancelled'"


def test_enum_values_match_design():
    assert [m.value for m in ItemCondition] == [
        "new", "like_new", "good", "fair", "poor", "very_poor"
    ]
    assert [m.value for m in ItemStatus] == ["listed", "reserved", "sold", "withdrawn"]
    assert [m.value for m in TransactionStatus] == [
        "purchased", "shipped", "completed", "cancelled"
    ]


def test_single_alembic_head():
    assert len(_script().get_heads()) == 1


def test_migration_check_sql_matches_models():
    """CHECK 制約の式は autogenerate で比較されないため、モデルと migration の文字列を照合する。"""
    _, source = _initial_migration()
    for table in Base.metadata.tables.values():
        for c in table.constraints:
            if isinstance(c, CheckConstraint):
                pattern = re.escape(f'"{c.sqltext.text}"') + r",?\s*name=op\.f\(" + re.escape(
                    f'"{c.name}"'
                )
                assert re.search(pattern, source), c.name
    all_sources = "".join(Path(r.path).read_text() for r in _script().walk_revisions())
    for name in EXPECTED_UNIQUES | EXPECTED_INDEXES:
        assert f'"{name}"' in all_sources, name


def test_initial_categories_seed():
    module, _ = _initial_migration()
    rows = module.INITIAL_CATEGORIES
    assert [(order, name) for _, name, order in rows] == EXPECTED_CATEGORIES
    ids = [uuid.UUID(cid) for cid, _, _ in rows]
    assert len(set(ids)) == len(ids)
