"""初期マイグレーションの実 PostgreSQL 16 での検証（docs/database-schema.md §10.1 の 12 項目）。

使い捨ての PostgreSQL（compose とは別ポート・ボリュームなし）がある場合だけ実行する:

    docker run -d --rm --name furima-pg-test -p 127.0.0.1:55432:5432 \\
        -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=furima postgres:16
    MIGRATION_TEST_PG_PORT=55432 pytest -q tests/test_migration_postgres.py
    docker stop furima-pg-test

target=local の安全策（tests/test_migration_target.py）をそのまま使い、
LOCAL_COMPOSE_DB のポートだけを使い捨てコンテナのポートに差し替える。
テストの最初と最後に downgrade base を実行し、空の状態に戻す。
"""

import argparse
import os
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
import sqlalchemy
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.test_models import (
    EXPECTED_CATEGORIES,
    EXPECTED_CHECKS,
    EXPECTED_FKS,
    EXPECTED_INDEXES,
    EXPECTED_UNIQUES,
    TABLES,
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("MIGRATION_TEST_PG_PORT"),
    reason="使い捨て PostgreSQL がある場合のみ（MIGRATION_TEST_PG_PORT=<port>）",
)

BACKEND = Path(__file__).resolve().parents[1]

# (data_type, character_maximum_length, is_nullable)（docs/database-schema.md §5）
UUID_NN = ("uuid", None, "NO")
TSTZ_NN = ("timestamp with time zone", None, "NO")
TSTZ_NULL = ("timestamp with time zone", None, "YES")
EXPECTED_COLUMNS = {
    "users": {
        "id": UUID_NN,
        "firebase_uid": ("character varying", 128, "NO"),
        "display_name": ("character varying", 50, "NO"),
        "created_at": TSTZ_NN,
        "updated_at": TSTZ_NN,
    },
    "categories": {
        "id": UUID_NN,
        "name": ("character varying", 50, "NO"),
        "sort_order": ("integer", None, "NO"),
    },
    "items": {
        "id": UUID_NN,
        "seller_id": UUID_NN,
        "category_id": UUID_NN,
        "name": ("character varying", 100, "NO"),
        "description": ("character varying", 2000, "NO"),
        "brand": ("character varying", 100, "YES"),
        "condition": ("character varying", 20, "NO"),
        "price": ("integer", None, "NO"),
        "status": ("character varying", 20, "NO"),
        "created_at": TSTZ_NN,
        "updated_at": TSTZ_NN,
    },
    "item_images": {
        "id": UUID_NN,
        "item_id": UUID_NN,
        "storage_key": ("character varying", 255, "NO"),
        "sort_order": ("smallint", None, "NO"),
        "created_at": TSTZ_NN,
    },
    "transactions": {
        "id": UUID_NN,
        "item_id": UUID_NN,
        "buyer_id": UUID_NN,
        "price": ("integer", None, "NO"),
        "status": ("character varying", 20, "NO"),
        "created_at": TSTZ_NN,
        "updated_at": TSTZ_NN,
        "shipped_at": TSTZ_NULL,
        "completed_at": TSTZ_NULL,
        "cancelled_at": TSTZ_NULL,
    },
    "image_uploads": {
        "id": UUID_NN,
        "uploader_id": UUID_NN,
        "storage_key": ("character varying", 255, "NO"),
        "content_type": ("character varying", 50, "NO"),
        "size_bytes": ("integer", None, "NO"),
        "created_at": TSTZ_NN,
        "expires_at": TSTZ_NN,
    },
    "ai_usage_events": {
        "id": UUID_NN,
        "user_id": UUID_NN,
        "created_at": TSTZ_NN,
    },
}
EXPECTED_DEFAULTS = {
    ("categories", "sort_order"): "0",
    ("items", "status"): "'listed'::character varying",
    ("transactions", "status"): "'purchased'::character varying",
}


@pytest.fixture
def pg(monkeypatch, tmp_path):
    import migrations.target as target_module

    port = int(os.environ["MIGRATION_TEST_PG_PORT"])
    assert port != 5432, "共有の docker compose DB（5432）は使わない"
    monkeypatch.setitem(target_module.LOCAL_COMPOSE_DB, "port", port)
    monkeypatch.chdir(tmp_path)  # backend/.env を読まない

    def alembic(cmd: str, *args) -> None:
        cfg = Config()
        cfg.set_main_option("script_location", str(BACKEND / "migrations"))
        cfg.set_main_option("path_separator", "os")
        cfg.cmd_opts = argparse.Namespace(x=["target=local"])
        getattr(command, cmd)(cfg, *args)

    url = target_module.local_compose_url("127.0.0.1")
    engine = sqlalchemy.create_engine(url, connect_args={"hostaddr": "127.0.0.1"})
    alembic("downgrade", "base")
    try:
        yield alembic, engine
    finally:
        alembic("downgrade", "base")
        engine.dispose()


def _public_tables(conn) -> set[str]:
    rows = conn.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    ).scalars()
    return set(rows) - {"alembic_version"}


def _public_indexes(conn) -> set[str]:
    rows = conn.execute(
        text(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
            " AND tablename <> 'alembic_version'"
        )
    ).scalars()
    return set(rows)


def _version(conn) -> str | None:
    if conn.execute(text("SELECT to_regclass('public.alembic_version')")).scalar() is None:
        return None
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar()


def _head() -> str:
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    cfg.set_main_option("path_separator", "os")
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1  # 10. 単一 head
    return heads[0]


@contextmanager
def _violates(conn, constraint: str):
    """SAVEPOINT 内で実行し、指定の制約違反で失敗することを確認する。"""
    sp = conn.begin_nested()
    with pytest.raises(IntegrityError) as info:
        yield
        sp.commit()  # 到達したら失敗（例外が出なかった）
    sp.rollback()
    assert info.value.orig.diag.constraint_name == constraint


def _ok(conn, sql: str, **params):
    sp = conn.begin_nested()
    result = conn.execute(text(sql), params)
    sp.commit()
    return result


def test_initial_migration_on_real_postgres(pg):
    alembic, engine = pg
    head = _head()

    # 1. upgrade head（空の DB に適用できる）
    alembic("upgrade", "head")

    # 4. 永続化: マイグレーションとは別の接続から確認する
    with engine.connect() as conn:
        assert _version(conn) == head
        assert _public_tables(conn) == TABLES
        _assert_columns(conn)
        _assert_constraints_and_indexes(conn)  # 11. 制約名
        _assert_seed(conn)  # 12. 初期データ

    # 5. Base.metadata との整合性（差分があれば AutoGenerateDiffsDetected）
    alembic("check")

    # 6〜9. 制約の動作（最後に rollback して空に戻す）
    with engine.connect() as conn:
        trans = conn.begin()
        _assert_behaviors(conn)
        trans.rollback()

    # 2a. downgrade -1: 最新の revision（ai_usage_events）だけが削除され、他は残る
    alembic("downgrade", "-1")
    with engine.connect() as conn:
        assert _public_tables(conn) == TABLES - {"ai_usage_events"}
        _assert_seed(conn)
    alembic("upgrade", "head")

    # 2b. downgrade（base まで）: すべてのテーブル・インデックス・初期データが削除される
    alembic("downgrade", "base")
    with engine.connect() as conn:
        assert _version(conn) is None
        assert _public_tables(conn) == set()
        assert _public_indexes(conn) == set()
        assert conn.execute(text("SELECT to_regclass('public.categories')")).scalar() is None

    # 3. 再 upgrade head
    alembic("upgrade", "head")
    with engine.connect() as conn:
        assert _version(conn) == head
        assert _public_tables(conn) == TABLES
        _assert_seed(conn)
    alembic("check")


def _assert_columns(conn) -> None:
    rows = conn.execute(
        text(
            "SELECT table_name, column_name, data_type, character_maximum_length,"
            " is_nullable, column_default FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name <> 'alembic_version'"
        )
    ).all()
    actual: dict[str, dict[str, tuple]] = {}
    defaults = {}
    for table, column, dtype, length, nullable, default in rows:
        actual.setdefault(table, {})[column] = (dtype, length, nullable)
        defaults[(table, column)] = default
    assert actual == EXPECTED_COLUMNS
    for key, expected in EXPECTED_DEFAULTS.items():
        assert defaults[key] == expected, key
    for table, columns in EXPECTED_COLUMNS.items():
        for column in ("created_at", "updated_at"):
            if column in columns:
                assert defaults[(table, column)] == "now()", (table, column)
        assert defaults[(table, "id")] is None  # UUID はアプリ側で uuid4 を発行


def _assert_constraints_and_indexes(conn) -> None:
    rows = conn.execute(
        text(
            "SELECT c.conname, c.contype, t.relname FROM pg_constraint c"
            " JOIN pg_class t ON t.oid = c.conrelid"
            " JOIN pg_namespace n ON n.oid = t.relnamespace"
            " WHERE n.nspname = 'public' AND t.relname <> 'alembic_version'"
        )
    ).all()
    by_type: dict[str, set[str]] = {}
    for name, contype, _ in rows:
        by_type.setdefault(contype, set()).add(name)
    assert by_type["c"] == EXPECTED_CHECKS
    assert by_type["u"] == EXPECTED_UNIQUES
    assert by_type["p"] == {f"pk_{t}" for t in TABLES}
    assert by_type["f"] == {
        f"fk_{table}_{column}_{ref}" for (table, column), (ref, _) in EXPECTED_FKS.items()
    }

    # FK の参照先と ON DELETE（r = RESTRICT, c = CASCADE）
    fks = conn.execute(
        text(
            "SELECT t.relname, a.attname, r.relname, c.confdeltype FROM pg_constraint c"
            " JOIN pg_class t ON t.oid = c.conrelid"
            " JOIN pg_class r ON r.oid = c.confrelid"
            " JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]"
            " WHERE c.contype = 'f'"
        )
    ).all()
    ondelete = {"r": "RESTRICT", "c": "CASCADE"}
    assert {(t, col): (ref, ondelete[d]) for t, col, ref, d in fks} == EXPECTED_FKS

    # インデックス（PK・UNIQUE 制約のインデックスを除く）と定義
    defs = dict(
        conn.execute(
            text(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'"
                " AND tablename <> 'alembic_version'"
            )
        ).all()
    )
    constraint_indexes = EXPECTED_UNIQUES | {f"pk_{t}" for t in TABLES}
    assert set(defs) - constraint_indexes == EXPECTED_INDEXES
    partial = defs["uq_transactions_item_id_active"]
    assert partial.startswith("CREATE UNIQUE INDEX")
    assert "(item_id) WHERE ((status)::text <> 'cancelled'::text)" in partial
    assert defs["ix_items_category_id_status_created_at"].endswith(
        "(category_id, status, created_at)"
    )


def _assert_seed(conn) -> None:
    from tests.test_models import _initial_migration

    module, _ = _initial_migration()
    rows = conn.execute(text("SELECT id, name, sort_order FROM categories")).all()
    expected = {(uuid.UUID(cid), name, order) for cid, name, order in module.INITIAL_CATEGORIES}
    assert set(rows) == expected
    assert sorted((order, name) for _, name, order in rows) == EXPECTED_CATEGORIES


def _assert_behaviors(conn) -> None:
    def new_user(uid: str) -> uuid.UUID:
        user_id = uuid.uuid4()
        _ok(
            conn,
            "INSERT INTO users (id, firebase_uid, display_name) VALUES (:id, :uid, 'u')",
            id=user_id,
            uid=uid,
        )
        return user_id

    seller = new_user("seller-uid")
    buyer = new_user("buyer-uid")
    category = conn.execute(text("SELECT id FROM categories WHERE name = 'メンズ'")).scalar_one()

    item_sql = (
        "INSERT INTO items (id, seller_id, category_id, name, description, brand, condition, price)"
        " VALUES (:id, :seller, :category, :name, 'desc', :brand, :condition, :price)"
    )

    def item_params(**overrides):
        params = {
            "id": uuid.uuid4(),
            "seller": seller,
            "category": category,
            "name": "白スニーカー",
            "brand": None,
            "condition": "good",
            "price": 3200,
        }
        params.update(overrides)
        return params

    item = item_params()
    _ok(conn, item_sql, **item)
    status = conn.execute(text("SELECT status FROM items WHERE id = :id"), item).scalar_one()
    assert status == "listed"  # 既定値
    for price in (1, 9_999_999):  # 境界値は成功
        _ok(conn, item_sql, **item_params(price=price))

    # ---- 6. 外部キー制約
    with _violates(conn, "fk_items_seller_id_users"):
        conn.execute(text(item_sql), item_params(seller=uuid.uuid4()))
    with _violates(conn, "fk_items_category_id_categories"):
        conn.execute(text(item_sql), item_params(category=uuid.uuid4()))
    with _violates(conn, "fk_transactions_buyer_id_users"):
        conn.execute(
            text("INSERT INTO transactions (id, item_id, buyer_id, price) VALUES (:i, :it, :b, 1)"),
            {"i": uuid.uuid4(), "it": item["id"], "b": uuid.uuid4()},
        )
    # RESTRICT: 使用中のユーザー・カテゴリは削除できない
    with _violates(conn, "fk_items_seller_id_users"):
        conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": seller})
    with _violates(conn, "fk_items_category_id_categories"):
        conn.execute(text("DELETE FROM categories WHERE id = :id"), {"id": category})

    # ---- 7. CHECK 制約
    for price in (0, 10_000_000):
        with _violates(conn, "ck_items_price_range"):
            conn.execute(text(item_sql), item_params(price=price))
    with _violates(conn, "ck_items_condition"):
        conn.execute(text(item_sql), item_params(condition="broken"))
    with _violates(conn, "ck_items_status"):
        conn.execute(text("UPDATE items SET status = 'deleted' WHERE id = :id"), item)
    with _violates(conn, "ck_items_name_not_blank"):
        conn.execute(text(item_sql), item_params(name="   "))
    with _violates(conn, "ck_items_brand_not_blank"):
        conn.execute(text(item_sql), item_params(brand=" "))
    with _violates(conn, "ck_users_display_name_not_blank"):
        conn.execute(
            text("INSERT INTO users (id, firebase_uid, display_name) VALUES (:i, 'x', '  ')"),
            {"i": uuid.uuid4()},
        )
    with _violates(conn, "ck_categories_sort_order_non_negative"):
        conn.execute(
            text("INSERT INTO categories (id, name, sort_order) VALUES (:i, 'x', -1)"),
            {"i": uuid.uuid4()},
        )

    image_sql = (
        "INSERT INTO item_images (id, item_id, storage_key, sort_order)"
        " VALUES (:id, :item, :key, :order)"
    )

    def image(order: int, key: str | None = None, item_id=None):
        return {
            "id": uuid.uuid4(),
            "item": item_id or item["id"],
            "key": key or f"images/{uuid.uuid4()}.jpg",
            "order": order,
        }

    for order in range(5):  # 0〜4 の 5 枚まで
        _ok(conn, image_sql, **image(order))
    for order in (5, -1):
        with _violates(conn, "ck_item_images_sort_order_range"):
            conn.execute(text(image_sql), image(order, item_id=uuid.uuid4()))

    tx_sql = (
        "INSERT INTO transactions (id, item_id, buyer_id, price, status,"
        " shipped_at, completed_at, cancelled_at)"
        " VALUES (:id, :item, :buyer, :price, :status, :shipped, :completed, :cancelled)"
    )

    def tx(item_id, status="purchased", shipped=None, completed=None, cancelled=None, price=3200):
        return {
            "id": uuid.uuid4(),
            "item": item_id,
            "buyer": buyer,
            "price": price,
            "status": status,
            "shipped": shipped,
            "completed": completed,
            "cancelled": cancelled,
        }

    other = item_params()
    _ok(conn, item_sql, **other)
    now = conn.execute(text("SELECT now()")).scalar_one()
    for price in (0, 10_000_000):
        with _violates(conn, "ck_transactions_price_range"):
            conn.execute(text(tx_sql), tx(other["id"], price=price))
    with _violates(conn, "ck_transactions_status"):
        conn.execute(text(tx_sql), tx(other["id"], status="refunded"))
    # 状態と日時の不整合
    invalid = [
        ("ck_transactions_shipped_at", {"status": "shipped"}),
        ("ck_transactions_shipped_at", {"shipped": now}),
        ("ck_transactions_completed_at", {"status": "completed", "shipped": now}),
        ("ck_transactions_shipped_at", {"status": "completed", "completed": now}),
        ("ck_transactions_cancelled_at", {"status": "cancelled"}),
        ("ck_transactions_cancelled_at", {"cancelled": now}),
        ("ck_transactions_completed_at", {"completed": now, "shipped": now, "status": "shipped"}),
    ]
    for constraint, fields in invalid:
        with _violates(conn, constraint):
            conn.execute(text(tx_sql), tx(other["id"], **fields))
    # 許可される 4 通り（item ごとに 1 件ずつ）
    for fields in (
        {},
        {"status": "shipped", "shipped": now},
        {"status": "completed", "shipped": now, "completed": now},
        {"status": "cancelled", "cancelled": now},
    ):
        target = item_params()
        _ok(conn, item_sql, **target)
        _ok(conn, tx_sql, **tx(target["id"], **fields))

    upload_sql = (
        "INSERT INTO image_uploads (id, uploader_id, storage_key, content_type, size_bytes,"
        " expires_at) VALUES (:id, :user, :key, :ctype, :size, :expires)"
    )

    def upload(**overrides):
        params = {
            "id": uuid.uuid4(),
            "user": seller,
            "key": f"images/{uuid.uuid4()}.webp",
            "ctype": "image/webp",
            "size": 1024,
            "expires": None,
        }
        params.update(overrides)
        return params

    upload_ok = upload()
    _ok(conn, upload_sql.replace(":expires", "now() + interval '24 hours'"), **upload_ok)
    tomorrow = "now() + interval '24 hours'"
    for constraint, fields in (
        ("ck_image_uploads_content_type", {"ctype": "image/gif"}),
        ("ck_image_uploads_size_bytes", {"size": 0}),
        ("ck_image_uploads_size_bytes", {"size": 5_242_881}),
    ):
        with _violates(conn, constraint):
            conn.execute(text(upload_sql.replace(":expires", tomorrow)), upload(**fields))
    _ok(conn, upload_sql.replace(":expires", tomorrow), **upload(size=5_242_880))
    with _violates(conn, "ck_image_uploads_expires_after_created"):
        conn.execute(text(upload_sql.replace(":expires", "now()")), upload())

    # ---- 8. UNIQUE 制約
    with _violates(conn, "uq_users_firebase_uid"):
        conn.execute(
            text(
                "INSERT INTO users (id, firebase_uid, display_name)"
                " VALUES (:i, 'seller-uid', 'x')"
            ),
            {"i": uuid.uuid4()},
        )
    with _violates(conn, "uq_categories_name"):
        conn.execute(
            text("INSERT INTO categories (id, name) VALUES (:i, 'メンズ')"), {"i": uuid.uuid4()}
        )
    used_key = conn.execute(
        text("SELECT storage_key FROM item_images WHERE item_id = :id AND sort_order = 0"), item
    ).scalar_one()
    second = item_params()
    _ok(conn, item_sql, **second)
    with _violates(conn, "uq_item_images_storage_key"):
        conn.execute(text(image_sql), image(0, key=used_key, item_id=second["id"]))
    with _violates(conn, "uq_item_images_item_id_sort_order"):
        conn.execute(text(image_sql), image(0))
    with _violates(conn, "uq_image_uploads_storage_key"):
        conn.execute(text(upload_sql.replace(":expires", tomorrow)), upload(key=upload_ok["key"]))

    # ---- 9. 部分一意インデックス（キャンセル以外の取引は 1 商品 1 件）
    target = item_params()
    _ok(conn, item_sql, **target)
    first = tx(target["id"])
    _ok(conn, tx_sql, **first)
    with _violates(conn, "uq_transactions_item_id_active"):
        conn.execute(text(tx_sql), tx(target["id"]))
    _ok(
        conn,
        "UPDATE transactions SET status = 'cancelled', cancelled_at = now() WHERE id = :id",
        id=first["id"],
    )
    again = tx(target["id"])
    _ok(conn, tx_sql, **again)  # キャンセル後は作成できる
    _ok(
        conn,
        "UPDATE transactions SET status = 'completed', shipped_at = now(), completed_at = now()"
        " WHERE id = :id",
        id=again["id"],
    )
    with _violates(conn, "uq_transactions_item_id_active"):  # completed も対象（売却済み）
        conn.execute(text(tx_sql), tx(target["id"]))

    # ---- 6（続き）RESTRICT / CASCADE の動作
    with _violates(conn, "fk_transactions_item_id_items"):
        conn.execute(text("DELETE FROM items WHERE id = :id"), target)
    # 画像は商品の削除で CASCADE（取引のない商品）
    _ok(conn, "DELETE FROM items WHERE id = :id", **item)
    remaining = conn.execute(
        text("SELECT count(*) FROM item_images WHERE item_id = :id"), item
    ).scalar_one()
    assert remaining == 0
    # 未紐付け画像はユーザーの削除で CASCADE（商品・取引のないユーザー）
    lonely = new_user("lonely-uid")
    _ok(conn, upload_sql.replace(":expires", tomorrow), **upload(user=lonely))
    _ok(conn, "DELETE FROM users WHERE id = :id", id=lonely)
    count = conn.execute(
        text("SELECT count(*) FROM image_uploads WHERE uploader_id = :id"), {"id": lonely}
    ).scalar_one()
    assert count == 0
