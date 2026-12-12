"""MerRec のスキーマ（ML-00 で確認した 25 列）と列の役割（特徴量／管理用）."""

from __future__ import annotations

import pyarrow as pa

# ML-00（ml00_dataset_research.md §4）で確認した 25 列と型
EXPECTED_SCHEMA: dict[str, str] = {
    "user_id": "int64",
    "stime": "timestamp",
    "session_id": "string",
    "sequence_id": "string",
    "sequence_length": "int64",
    "event_id": "string",
    "item_id": "int64",
    "product_id": "string",
    "name": "string",
    "price": "float64",
    "c0_name": "string",
    "c0_id": "int64",
    "c1_name": "string",
    "c1_id": "int64",
    "c2_name": "string",
    "c2_id": "int64",
    "brand_name": "string",
    "brand_id": "int64",
    "item_condition_id": "int64",
    "item_condition_name": "string",
    "size_name": "string",
    "size_id": "int64",
    "color": "string",
    "shipper_id": "int64",
    "shipper_name": "string",
}

EVENT_IDS = (
    "item_view",
    "item_like",
    "item_add_to_cart_tap",
    "offer_make",
    "buy_start",
    "buy_comp",
)

# ML-01 の学習特徴量の候補（出品時点でアプリが入力しうる商品属性のみ）
PRICE_FEATURE_COLUMNS = (
    "name",
    "c0_id",
    "c0_name",
    "c1_id",
    "c1_name",
    "c2_id",
    "c2_name",
    "brand_id",
    "brand_name",
    "item_condition_id",
    "item_condition_name",
    "shipper_id",
    "shipper_name",
    "size_id",
    "size_name",
    "color",
)
# 価格予測用データに保持するが、学習特徴量にしてはならない列（管理・集計・ラベル・分割）
PRICE_NON_FEATURE_COLUMNS = (
    "item_id",
    "product_id",
    "label_price",
    "first_seen_utc",
    "split",
    "source_file",
    "source_row",
    "n_rows_total",
    "n_candidate_rows",
    "attr_conflict",
    "near_dup_key",
    "near_dup_strict",
    "near_dup_excluded",
    "near_dup_reason",
    "sample_hash",
)
# いかなる場合も ML-01 の特徴量に含めてはならない列（行動ログ・識別子・時刻・ラベル）
FORBIDDEN_PRICE_FEATURES = frozenset(
    {
        "user_id",
        "user_pseudo_id",
        "session_id",
        "sequence_id",
        "sequence_length",
        "event_id",
        "stime",
        "item_id",
        "product_id",
        "price",
        "label_price",
        "first_seen_utc",
        "split",
        "source_file",
        "source_row",
        "n_rows_total",
        "n_candidate_rows",
        "near_dup_key",
        "near_dup_excluded",
        "sample_hash",
    }
)

# 価格予測用の読み込み列（行動ログ・ユーザー系の列は読まない）
PRICE_READ_COLUMNS = ("item_id", "stime", "price", "product_id") + PRICE_FEATURE_COLUMNS
# 最早観測行で同一価格・属性競合時に用いる決定規則のキー（ML-00 実験計画 §1.1 の順序）
ATTR_KEY_COLUMNS = (
    "name",
    "c0_id",
    "c1_id",
    "c2_id",
    "brand_id",
    "item_condition_id",
    "size_id",
    "color",
    "shipper_id",
)
# 推薦評価用（ML-02-A）のイベント列。user_id は仮名化して出力し、生の値は保存しない。
REC_READ_COLUMNS = (
    "user_id",
    "session_id",
    "sequence_id",
    "sequence_length",
    "stime",
    "item_id",
    "event_id",
    "name",
    "price",
    "c0_id",
    "c1_id",
    "c2_id",
    "brand_id",
    "item_condition_id",
    "size_id",
    "color",
    "shipper_id",
)
REC_SNAPSHOT_COLUMNS = REC_READ_COLUMNS[7:]


class SchemaError(Exception):
    """スキーマ不一致（列名は定数由来のみ。外部データの値は保持しない）."""

    def __init__(self, code: str, columns: tuple[str, ...] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.columns = columns


def _type_ok(actual: pa.DataType, expected: str) -> bool:
    if expected == "int64":
        return pa.types.is_int64(actual)
    if expected == "float64":
        return pa.types.is_float64(actual)
    if expected == "string":
        return pa.types.is_string(actual) or pa.types.is_large_string(actual)
    if expected == "timestamp":
        return pa.types.is_timestamp(actual)
    return False


def validate_schema(schema: pa.Schema, required: tuple[str, ...]) -> None:
    """必要列の存在と型を検証する。不足・型不一致は SchemaError（処理を停止する）."""
    names = set(schema.names)
    missing = tuple(c for c in required if c not in names)
    if missing:
        raise SchemaError("S_MISSING_COLUMNS", missing)
    bad = tuple(c for c in required if not _type_ok(schema.field(c).type, EXPECTED_SCHEMA[c]))
    if bad:
        raise SchemaError("S_TYPE_MISMATCH", bad)


def feature_columns(columns: list[str] | tuple[str, ...]) -> list[str]:
    """許可リストに含まれる学習特徴量のみを返す（管理用列は自動的に除かれる）."""
    return [c for c in columns if c in PRICE_FEATURE_COLUMNS]


def assert_no_leaky_features(columns: list[str] | tuple[str, ...]) -> None:
    leaked = sorted(set(columns) & FORBIDDEN_PRICE_FEATURES)
    unknown = sorted(set(columns) - set(PRICE_FEATURE_COLUMNS) - FORBIDDEN_PRICE_FEATURES)
    if leaked or unknown:
        raise SchemaError("S_LEAKY_FEATURES", tuple(c for c in leaked if c in EXPECTED_SCHEMA))


# ---------------------------------------------------------------- 出力スキーマ（R1-09-2・R1-11）
#
# 価格予測用データの列の役割:
#   feature: ML-01 の学習特徴量（PRICE_FEATURE_COLUMNS のみ）
#   label  : 教師ラベル（label_price）
#   admin  : 分割・由来・リーク検証に必要な管理列（学習特徴量にしてはならない）
# これ以外の列（user_id・行動ログ・セッション・系列・event_id・stime・price 等）は出力に含めない。

_ARROW = {
    "int64": pa.int64(),
    "float64": pa.float64(),
    "string": pa.string(),
    "timestamp": pa.timestamp("us", tz="UTC"),
}


def _field(name: str, kind: str | None = None) -> pa.Field:
    return pa.field(name, _ARROW[kind or EXPECTED_SCHEMA[name]])


PRICE_ITEM_ADMIN_FIELDS = (
    pa.field("item_id", pa.int64()),
    pa.field("first_seen_utc", _ARROW["timestamp"]),
    pa.field("product_id", pa.string()),
    pa.field("source_file", pa.string()),
    pa.field("source_row", pa.int64()),
    pa.field("n_rows_total", pa.int64()),
    pa.field("n_candidate_rows", pa.int64()),
    pa.field("attr_conflict", pa.bool_()),
)
PRICE_SPLIT_ADMIN_FIELDS = (
    pa.field("split", pa.string()),
    pa.field("near_dup_key", pa.string()),
    pa.field("near_dup_strict", pa.bool_()),
    pa.field("near_dup_excluded", pa.bool_()),
    pa.field("near_dup_reason", pa.string()),
    pa.field("sample_hash", pa.float64()),
)
# 中間データ（price_items_all.parquet）: 1 行 1 商品、分割前
PRICE_ITEMS_SCHEMA = pa.schema(
    [
        PRICE_ITEM_ADMIN_FIELDS[0],
        pa.field("label_price", pa.float64()),
        PRICE_ITEM_ADMIN_FIELDS[1],
        *[_field(c) for c in PRICE_FEATURE_COLUMNS],
        *PRICE_ITEM_ADMIN_FIELDS[2:],
    ]
)
# 分割済みデータ（train / valid / holdout/test.parquet）
PRICE_SPLIT_SCHEMA = pa.schema([*PRICE_ITEMS_SCHEMA, *PRICE_SPLIT_ADMIN_FIELDS])
PRICE_COLUMN_ROLES: dict[str, str] = {
    **{c: "feature" for c in PRICE_FEATURE_COLUMNS},
    "label_price": "label",
    **{f.name: "admin" for f in (*PRICE_ITEM_ADMIN_FIELDS, *PRICE_SPLIT_ADMIN_FIELDS)},
}
# 出力に含めてはならない列（行動ログ・ユーザー・セッション・系列・生の時刻と価格）
FORBIDDEN_PRICE_OUTPUT_COLUMNS = frozenset(
    {
        "user_id",
        "user_pseudo_id",
        "session_id",
        "sequence_id",
        "sequence_length",
        "event_id",
        "stime",
        "price",
        "period",
    }
)
assert set(PRICE_NON_FEATURE_COLUMNS) <= set(PRICE_COLUMN_ROLES)

# 推薦評価用イベント（rec/events.parquet）
REC_EVENTS_SCHEMA = pa.schema(
    [
        pa.field("user_pseudo_id", pa.string()),
        _field("sequence_id"),
        _field("session_id"),
        _field("sequence_length"),
        _field("stime"),
        _field("item_id"),
        _field("event_id"),
        *[_field(c) for c in REC_SNAPSHOT_COLUMNS],
        pa.field("source_file", pa.string()),
        pa.field("period", pa.string()),
    ]
)
FORBIDDEN_REC_OUTPUT_COLUMNS = frozenset({"user_id"})


def validate_output_schema(schema: pa.Schema, expected: pa.Schema, forbidden: frozenset) -> None:
    """実際の出力列全体（名前・順序・型）を検査する。禁止列・未知列・不足・型不一致は停止.

    例外の columns には定数由来の列名（禁止列）のみを含め、未知列の名前は含めない。
    """
    names = list(schema.names)
    bad = tuple(sorted(set(names) & forbidden))
    if bad:
        raise SchemaError("S_FORBIDDEN_COLUMNS", bad)
    if len(names) != len(set(names)) or set(names) - set(expected.names):
        raise SchemaError("S_UNEXPECTED_COLUMNS")
    missing = tuple(c for c in expected.names if c not in names)
    if missing:
        raise SchemaError("S_MISSING_COLUMNS", missing)
    if names != list(expected.names):
        raise SchemaError("S_COLUMN_ORDER")
    mismatched = tuple(f.name for f in expected if not schema.field(f.name).type.equals(f.type))
    if mismatched:
        raise SchemaError("S_TYPE_MISMATCH", mismatched)


def validate_price_output(schema: pa.Schema, split: bool = True) -> None:
    expected = PRICE_SPLIT_SCHEMA if split else PRICE_ITEMS_SCHEMA
    validate_output_schema(schema, expected, FORBIDDEN_PRICE_OUTPUT_COLUMNS)


def extract_features(table: pa.Table) -> pa.Table:
    """学習用特徴量の抽出インターフェース.

    入力テーブル全体のスキーマを先に検査し（禁止列・未知列があれば停止）、その後で許可リストの
    特徴量だけを返す。「許可列に絞ってから検査する」循環的な処理にしない。
    """
    validate_price_output(table.schema, split="split" in table.column_names)
    features = list(PRICE_FEATURE_COLUMNS)
    assert_no_leaky_features(features)
    return table.select(features)
