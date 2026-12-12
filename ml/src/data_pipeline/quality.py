"""シャードの読み込み・データ品質検証・リーク不変条件の検査.

出力（レポート・例外）には集計値・定数由来の列名・コードのみを含め、実データの値
（商品名・ID・セッション等）を含めない。
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .config import Splits
from .schema import (
    EVENT_IDS,
    EXPECTED_SCHEMA,
    PRICE_FEATURE_COLUMNS,
    SchemaError,
    assert_no_leaky_features,
    validate_price_output,
    validate_schema,
)

UTC_US = pa.timestamp("us", tz="UTC")
STRING_COLUMNS = tuple(c for c, t in EXPECTED_SCHEMA.items() if t == "string")
EVENT_KEY = ("user_id", "session_id", "sequence_id", "stime", "item_id", "event_id")

# 列ごとの扱い（一律除外・一律補完はしない）。レポートと README に転記する。
COLUMN_POLICIES = {
    "item_id": "null の行は商品に帰属できないため両系統から除外（件数記録）。値の意味は解釈しない",
    "stime": "UTC として解釈（tz なしは UTC を付与、tz ありは UTC へ変換）。null の行を含む商品は"
    "最早時刻を決められないため価格系統から除外。期間外は分割段階で除外",
    "price": "null・NaN・±inf・0 以下は無効。最早観測行の価格が無効な商品は除外し、後続時刻の価格で"
    "置き換えない。上限側の外れ値は前処理では除外しない（学習時に train から決める）",
    "name": "null・空文字列は欠損として保持（正規化タイトルは空）",
    "c0/c1/c2": "null は欠損カテゴリとして保持。名称と ID の不整合は件数のみ記録",
    "brand": "brand_id=0 かつ brand_name null を欠損ブランドとして保持。その他の不整合は件数のみ",
    "item_condition_id": "値はそのまま保持。ID 0 の意味は未確認で解釈しない（範囲外は件数記録）",
    "shipper_id": "値はそのまま保持。意味（どちらが負担するかの対応）は名称列を参照し推測しない",
    "size/color": "null・空文字列は欠損として保持",
    "user_id/session_id/sequence_id/event_id": "推薦評価系統でのみ必須。null・空・未知の"
    " event_id の行は推薦評価系統から除外（件数記録）",
}


class InvariantError(Exception):
    """リーク防止・整合性の不変条件違反（固定コードのみ）."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------- 読み込み


def normalize_stime(col: pa.ChunkedArray | pa.Array) -> pa.ChunkedArray | pa.Array:
    """timestamp 列を UTC・マイクロ秒に統一する（tz なしは UTC として解釈）."""
    if not pa.types.is_timestamp(col.type):
        raise SchemaError("S_TYPE_MISMATCH", ("stime",))
    try:
        return pc.cast(col, UTC_US)
    except pa.ArrowInvalid:
        raise SchemaError("S_TYPE_MISMATCH", ("stime",)) from None


def read_shard(path: Path, columns: tuple[str, ...]) -> pa.Table:
    """必要列のみ読み込み、スキーマ検証と stime の UTC 化を行う."""
    try:
        pf = pq.ParquetFile(path)
        validate_schema(pf.schema_arrow, columns)
        table = pf.read(columns=list(columns))
    except SchemaError:
        raise
    except (pa.ArrowException, OSError, ValueError, KeyError):
        raise SchemaError("S_UNREADABLE") from None
    if "stime" in columns:
        idx = table.schema.get_field_index("stime")
        table = table.set_column(idx, "stime", normalize_stime(table["stime"]))
    for c in columns:
        if pa.types.is_large_string(table.schema.field(c).type):
            idx = table.schema.get_field_index(c)
            table = table.set_column(idx, c, pc.cast(table[c], pa.string()))
    return table


def utc_scalar(value: dt.datetime) -> pa.Scalar:
    return pa.scalar(value, type=UTC_US)


def valid_price_mask(price: Any) -> pa.ChunkedArray:
    return pc.fill_null(pc.and_(pc.is_finite(price), pc.greater(price, 0.0)), False)


def _count(mask: Any) -> int:
    return int(pc.sum(pc.cast(pc.fill_null(mask, False), pa.int64())).as_py() or 0)


# ---------------------------------------------------------------- 品質検証


def file_quality(table: pa.Table, splits: Splits) -> dict[str, Any]:
    n = table.num_rows
    price = table["price"]
    stime = table["stime"]
    start, end = utc_scalar(splits.train_start), utc_scalar(splits.test_end)
    cond = table["item_condition_id"]
    cond_counts = {str(i): _count(pc.equal(cond, i)) for i in range(6)}
    cond_counts["null"] = table["item_condition_id"].null_count
    cond_counts["other"] = n - cond_counts["null"] - sum(cond_counts[str(i)] for i in range(6))
    dup_groups = (
        table.select(list(EVENT_KEY)).group_by(list(EVENT_KEY)).aggregate([([], "count_all")])
    )
    dups = int(pc.sum(pc.subtract(dup_groups["count_all"], 1)).as_py() or 0)
    return {
        "rows": n,
        "null_counts": {c: table[c].null_count for c in EXPECTED_SCHEMA},
        "empty_string_counts": {
            c: _count(pc.equal(pc.utf8_trim_whitespace(table[c]), "")) for c in STRING_COLUMNS
        },
        "price": {
            "null": price.null_count,
            "nan": _count(pc.is_nan(price)),
            "inf": _count(pc.is_inf(price)),
            "posinf": _count(pc.and_(pc.is_inf(price), pc.greater(price, 0.0))),
            "neginf": _count(pc.and_(pc.is_inf(price), pc.less(price, 0.0))),
            # nonpositive は有限の 0 以下（-inf は neginf のみに数える）
            "nonpositive_finite": _count(pc.and_(pc.is_finite(price), pc.less_equal(price, 0.0))),
            "nonpositive": _count(pc.less_equal(price, 0.0)),
            "valid": _count(valid_price_mask(price)),
        },
        "stime": {
            "null": stime.null_count,
            "before_period": _count(pc.less(stime, start)),
            "after_period": _count(pc.greater_equal(stime, end)),
        },
        "item_id": {
            "null": table["item_id"].null_count,
            "nonpositive": _count(pc.less_equal(table["item_id"], 0)),
        },
        "event_id_unknown": _count(
            pc.invert(pc.is_in(table["event_id"], value_set=pa.array(EVENT_IDS)))
        ),
        "sequence_length_nonpositive": _count(pc.less_equal(table["sequence_length"], 0)),
        "item_condition_id_counts": cond_counts,
        "consistency": {
            "brand_name_null_brand_id_nonzero": _count(
                pc.and_(pc.is_null(table["brand_name"]), pc.not_equal(table["brand_id"], 0))
            ),
            "brand_id_zero_brand_name_present": _count(
                pc.and_(pc.equal(table["brand_id"], 0), pc.is_valid(table["brand_name"]))
            ),
            **{
                f"{lvl}_name_id_null_mismatch": _count(
                    pc.xor(pc.is_null(table[f"{lvl}_name"]), pc.is_null(table[f"{lvl}_id"]))
                )
                for lvl in ("c0", "c1", "c2")
            },
        },
        "duplicate_events": dups,
        # 定義: 同一シャード内で EVENT_KEY（user_id, session_id, sequence_id, stime, item_id,
        # event_id）が一致する行の、各グループ 2 件目以降の数（シャード間の重複は含まない）
        "duplicate_events_within_shard": dups,
    }


def _distinct_pairs(table: pa.Table, a: str, b: str) -> pa.Table:
    return table.select([a, b]).group_by([a, b]).aggregate([])


def _multi_mapped(pairs: list[pa.Table], a: str, b: str) -> int:
    if not pairs:
        return 0
    merged = pa.concat_tables(pairs).group_by([a, b]).aggregate([])
    merged = merged.filter(pc.and_(pc.is_valid(merged[a]), pc.is_valid(merged[b])))
    per_key = merged.group_by(a).aggregate([([], "count_all")])
    return _count(pc.greater(per_key["count_all"], 1))


def _add(acc: dict[str, Any], new: dict[str, Any]) -> None:
    for k, v in new.items():
        if isinstance(v, dict):
            _add(acc.setdefault(k, {}), v)
        else:
            acc[k] = acc.get(k, 0) + v


def quality_report(paths: list[Path], splits: Splits, labels: list[str]) -> dict[str, Any]:
    """全 25 列を検証し、集計値のみの品質レポートを返す（異常スキーマは SchemaError で停止）."""
    if not paths:
        raise SchemaError("S_NO_FILES")
    total: dict[str, Any] = {}
    per_file = []
    mappings: dict[tuple[str, str], list[pa.Table]] = {
        ("c1_id", "c0_id"): [],
        ("c2_id", "c1_id"): [],
        ("item_condition_id", "item_condition_name"): [],
        ("shipper_id", "shipper_name"): [],
        ("brand_id", "brand_name"): [],
    }
    unexpected = 0
    for path, label in zip(paths, labels, strict=True):
        try:
            schema = pq.ParquetFile(path).schema_arrow
        except (pa.ArrowException, OSError, ValueError):
            raise SchemaError("S_UNREADABLE") from None
        unexpected += sum(name not in EXPECTED_SCHEMA for name in schema.names)
        table = read_shard(path, tuple(EXPECTED_SCHEMA))
        q = file_quality(table, splits)
        per_file.append({"file": label, "rows": q["rows"]})
        _add(total, q)
        for (a, b), acc in mappings.items():
            acc.append(_distinct_pairs(table, a, b))
    total["files"] = len(paths)
    total["per_file"] = per_file
    total["unexpected_columns"] = unexpected
    total["mapping_conflicts"] = {
        f"{a}_with_multiple_{b}": _multi_mapped(acc, a, b) for (a, b), acc in mappings.items()
    }
    total["policies"] = COLUMN_POLICIES
    return total


# ---------------------------------------------------------------- 不変条件（リーク防止）


def check_price_invariants(items: pa.Table, splits: Splits) -> dict[str, int]:
    """分割済みの価格予測用データ（全分割を結合したもの）の不変条件を検査する."""
    # 許可列へ絞らず、実際の出力列全体（名前・順序・型）を先に検査する（R1-09-2）
    try:
        validate_price_output(items.schema, split=True)
    except SchemaError as e:
        code = "I_FORBIDDEN_COLUMNS" if e.code == "S_FORBIDDEN_COLUMNS" else "I_OUTPUT_SCHEMA"
        raise InvariantError(code) from None
    if items.num_rows == 0:
        return {"items": 0}
    if items["item_id"].null_count:
        raise InvariantError("I_NULL_ITEM_ID")
    if pc.count_distinct(items["item_id"]).as_py() != items.num_rows:
        raise InvariantError("I_ITEM_IN_MULTIPLE_ROWS")
    bounds = {
        "train": (splits.train_start, splits.valid_start),
        "valid": (splits.valid_start, splits.test_start),
        "test": (splits.test_start, splits.test_end),
    }
    split_values = set(items["split"].to_pylist())
    if not split_values <= set(bounds):
        raise InvariantError("I_UNKNOWN_SPLIT")
    for name, (lo, hi) in bounds.items():
        part = items.filter(pc.equal(items["split"], name))
        t = part["first_seen_utc"]
        if part.num_rows and (
            _count(pc.less(t, utc_scalar(lo))) or _count(pc.greater_equal(t, utc_scalar(hi)))
        ):
            raise InvariantError("I_SPLIT_TIME_ORDER")
    if _count(pc.invert(valid_price_mask(items["label_price"]))):
        raise InvariantError("I_INVALID_LABEL")

    def keys(split: str, retained_only: bool) -> set[str]:
        mask = pc.equal(items["split"], split)
        if retained_only:
            mask = pc.and_(mask, pc.invert(items["near_dup_excluded"]))
        return set(items.filter(mask)["near_dup_key"].to_pylist())

    train_keys = keys("train", False)
    valid_kept = keys("valid", True)
    test_kept = keys("test", True)
    if valid_kept & train_keys or test_kept & train_keys or test_kept & valid_kept:
        raise InvariantError("I_NEAR_DUP_ACROSS_SPLITS")
    if _count(pc.and_(pc.equal(items["split"], "train"), items["near_dup_excluded"])):
        raise InvariantError("I_TRAIN_EXCLUDED")
    try:
        assert_no_leaky_features(list(PRICE_FEATURE_COLUMNS))
    except SchemaError:
        raise InvariantError("I_LEAKY_FEATURES") from None
    return {"items": items.num_rows, "checked_splits": len(split_values)}


def verify_label_provenance(
    items: pa.Table, shard_paths: dict[str, Path], limit: int = 1000
) -> int:
    """教師ラベル・属性・時刻が同じ観測行（source_file, source_row）由来であることを検証する.

    検査対象は item_id 昇順の先頭 limit 件（決定的）。不一致は InvariantError。
    """
    subset = items.sort_by("item_id").slice(0, limit)
    return verify_provenance_rows(subset, shard_paths)


def verify_provenance_rows(subset: pa.Table, shard_paths: dict[str, Path]) -> int:
    """subset の各商品について、由来行 (source_file, source_row) とラベル・属性・時刻を照合する."""
    checked = 0
    for source in sorted(set(subset["source_file"].to_pylist())):
        path = shard_paths.get(source)
        if path is None:
            raise InvariantError("I_PROVENANCE_SOURCE_MISSING")
        part = subset.filter(pc.equal(subset["source_file"], source))
        raw = read_shard(path, ("item_id", "stime", "price", "product_id") + PRICE_FEATURE_COLUMNS)
        idx = part["source_row"]
        if idx.null_count or _count(pc.less(idx, 0)) or _count(pc.greater_equal(idx, raw.num_rows)):
            raise InvariantError("I_LABEL_ATTR_PROVENANCE")  # 元データに存在しない行
        rows = raw.take(idx)
        same = [
            rows["item_id"].equals(part["item_id"]),
            rows["stime"].equals(part["first_seen_utc"]),
            rows["price"].equals(part["label_price"]),
            rows["product_id"].equals(part["product_id"]),
        ] + [rows[c].equals(part[c]) for c in PRICE_FEATURE_COLUMNS]
        if not all(same):
            raise InvariantError("I_LABEL_ATTR_PROVENANCE")
        checked += part.num_rows
    return checked


def check_rec_invariants(events: pa.Table, expected_rows: int) -> dict[str, int]:
    """推薦評価用イベントで履歴が失われていないこと・生の user_id がないことを検査する."""
    if "user_id" in events.column_names:
        raise InvariantError("I_RAW_USER_ID")
    if events.num_rows != expected_rows:
        raise InvariantError("I_EVENT_HISTORY_LOST")
    for col in ("user_pseudo_id", "sequence_id", "session_id", "stime", "item_id", "event_id"):
        if events[col].null_count:
            raise InvariantError("I_REC_NULL_KEY")
    return {"events": events.num_rows}


def check_candidates_as_of(
    candidates: pa.Table, query_time: dt.datetime, time_col: str = "snapshot_stime"
) -> None:
    """推薦候補の属性スナップショットがクエリ時刻以前のものだけであることを検査する（後続用）."""
    if candidates.num_rows and _count(
        pc.greater(candidates[time_col], utc_scalar(query_time.astimezone(dt.UTC)))
    ):
        raise InvariantError("I_FUTURE_SNAPSHOT")
