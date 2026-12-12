"""EDA（集計値のみ）。商品名・ユーザー ID・商品 ID・セッション ID 等の個別値は出力しない.

テキストのラベルは既知の安全な値（許可リスト）のみをそのまま出力し、それ以外は "<other>" に
集約する。test 分割は件数のみを集計し、教師ラベル（価格）の統計は train・valid のみで算出する。
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from .quality import read_shard, valid_price_mask
from .schema import ATTR_KEY_COLUMNS, EVENT_IDS
from .split import price_band, public_split_record

SAFE_LABELS = {
    "event_id": set(EVENT_IDS),
    "item_condition_name": {"New", "Like new", "Good", "Fair", "Poor"},
    "shipper_name": {"Buyer", "Seller"},
    "c0_name": {
        "Women",
        "Men",
        "Kids",
        "Home",
        "Beauty",
        "Electronics",
        "Toys & Collectibles",
        "Vintage & collectibles",
        "Sports & outdoors",
        "Handmade",
        "Books",
        "Other",
        "Office",
        "Tools",
        "Arts & Crafts",
        "Garden & Outdoor",
    },
}
EDA_COLUMNS = tuple(
    dict.fromkeys(
        (
            "user_id",
            "session_id",
            "sequence_id",
            "item_id",
            "stime",
            "event_id",
            "price",
            "c0_name",
            "item_condition_name",
            "shipper_name",
            "brand_name",
            "c2_name",
            "size_name",
            "color",
            *ATTR_KEY_COLUMNS,
        )
    )
)
QUANTILES = (0.1, 0.25, 0.5, 0.75, 0.9, 0.99)


def _safe_counts(values: list[Any], column: str) -> dict[str, int]:
    allowed = SAFE_LABELS[column]
    out: Counter[str] = Counter()
    for v in values:
        out["null" if v is None else v if v in allowed else "<other>"] += 1
    return dict(sorted(out.items()))


def _merge_counts(acc: dict[str, int], new: dict[str, int]) -> None:
    for k, v in new.items():
        acc[k] = acc.get(k, 0) + v


def _finite(values: pa.ChunkedArray | pa.Array) -> pa.ChunkedArray | pa.Array:
    arr = pc.drop_null(values)
    if pa.types.is_floating(arr.type):
        arr = arr.filter(pc.is_finite(arr))
    return arr


def numeric_summary(values: pa.ChunkedArray | pa.Array) -> dict[str, Any]:
    """有限の値のみの要約統計（null・NaN・±inf は除外。空なら件数 0 のみ）."""
    arr = _finite(values)
    if len(arr) == 0:
        return {"count": 0}
    qs = pc.quantile(arr, q=list(QUANTILES), interpolation="linear").to_pylist()
    return {
        "count": len(arr),
        "mean": pc.mean(arr).as_py(),
        "min": pc.min(arr).as_py(),
        "max": pc.max(arr).as_py(),
        "quantiles_linear": {str(q): v for q, v in zip(QUANTILES, qs, strict=True)},
    }


def _ratio(num: int, den: int) -> float | None:
    return num / den if den else None


def _n_changed(pairs: list[pa.Table], col: str) -> int:
    if not pairs:
        return 0
    merged = pa.concat_tables(pairs).group_by(["item_id", col]).aggregate([])
    per_item = merged.group_by("item_id").aggregate([([], "count_all")])
    return int(pc.sum(pc.cast(pc.greater(per_item["count_all"], 1), pa.int64())).as_py() or 0)


def _valid_key(t: pa.Table, a: str, b: str) -> pa.ChunkedArray:
    """複合キー (a, b) の有効条件: a が非 null かつ b が非 null・空白のみでない."""
    return pc.fill_null(
        pc.and_(pc.is_valid(t[a]), pc.not_equal(pc.utf8_trim_whitespace(t[b]), "")),
        False,
    )


def event_eda(shards: list[tuple[str, Path]]) -> dict[str, Any]:
    """生イベント（取得シャード）の集計。全体を一括で読み込まずシャード単位で集約する.

    分母の定義:
      - events: 読み込んだ全イベント行（欠損・無効を含む）
      - unique_items / unique_users: 非 null の item_id / user_id の異なり数
        （null は実体として数えない）
      - sessions / sequences: 有効な複合キー (user_id 非 null, session_id / sequence_id が非 null・
        非空白) の異なり数。構成要素が欠損した行は rows_invalid_session_key 等に別途数える
      - missing_rate: 列ごとの null 行数 / events（events=0 なら null）
      - top1pct_items_event_share: item_id が有効なイベント数を分母とする
      - 価格: 有限かつ 0 より大きい値のみを有効価格とし、価格の統計・価格変化は有効価格のみで算出。
        有効価格と無効価格の両方を持つ商品は items_with_valid_and_invalid_price として別に数える
    """
    totals: Counter[str] = Counter()
    per_file: dict[str, int] = {}
    per_month: dict[str, int] = {}
    nulls: Counter[str] = Counter()
    labels: dict[str, dict[str, int]] = {c: {} for c in SAFE_LABELS}
    items, users, sessions, sequences, item_counts, prices = [], [], [], [], [], []
    change_pairs: dict[str, list[pa.Table]] = {c: [] for c in ("price", *ATTR_KEY_COLUMNS)}
    price_validity: list[pa.Table] = []
    for label, path in sorted(shards):
        t = read_shard(path, EDA_COLUMNS)
        totals["events"] += t.num_rows
        per_file[label] = t.num_rows
        months = pc.strftime(pc.drop_null(t["stime"]), format="%Y-%m").to_pylist()
        _merge_counts(per_month, dict(Counter(months)))
        for c in EDA_COLUMNS:
            nulls[c] += t[c].null_count
        for c in SAFE_LABELS:
            _merge_counts(labels[c], _safe_counts(t[c].to_pylist(), c))
        price = t["price"]
        totals["price_null"] += price.null_count
        totals["price_nan"] += _count(pc.is_nan(price))
        totals["price_posinf"] += _count(pc.and_(pc.is_inf(price), pc.greater(price, 0.0)))
        totals["price_neginf"] += _count(pc.and_(pc.is_inf(price), pc.less(price, 0.0)))
        totals["price_nonpositive_finite"] += _count(
            pc.and_(pc.is_finite(price), pc.less_equal(price, 0.0))
        )
        valid_price = valid_price_mask(price)
        totals["price_valid"] += _count(valid_price)
        prices.append(price.filter(valid_price))
        has_item = pc.is_valid(t["item_id"])
        totals["events_with_item_id"] += _count(has_item)
        totals["events_with_user_id"] += _count(pc.is_valid(t["user_id"]))
        ti = t.filter(has_item)
        items.append(pc.unique(ti["item_id"]))
        users.append(pc.unique(pc.drop_null(t["user_id"])))
        for acc, col, counter in (
            (sessions, "session_id", "rows_invalid_session_key"),
            (sequences, "sequence_id", "rows_invalid_sequence_key"),
        ):
            ok = _valid_key(t, "user_id", col)
            totals[counter] += t.num_rows - _count(ok)
            acc.append(
                t.filter(ok).select(["user_id", col]).group_by(["user_id", col]).aggregate([])
            )
        item_counts.append(
            ti.select(["item_id"]).group_by("item_id").aggregate([([], "count_all")])
        )
        tv = ti.filter(valid_price_mask(ti["price"]))
        change_pairs["price"].append(
            tv.select(["item_id", "price"]).group_by(["item_id", "price"]).aggregate([])
        )
        flags = ti.select(["item_id"]).append_column(
            "valid", pc.cast(valid_price_mask(ti["price"]), pa.int64())
        )
        price_validity.append(
            flags.group_by("item_id").aggregate([("valid", "min"), ("valid", "max")])
        )
        for c in ATTR_KEY_COLUMNS:
            change_pairs[c].append(ti.select(["item_id", c]).group_by(["item_id", c]).aggregate([]))

    n = totals["events"]
    if n == 0:
        return {"events": 0}  # 空データでは比率・統計量を算出しない
    per_item = (
        pa.concat_tables(item_counts).group_by("item_id").aggregate([("count_all", "sum")])
    )["count_all_sum"]
    sorted_counts = sorted(per_item.to_pylist(), reverse=True)
    top = max(1, len(sorted_counts) // 100) if sorted_counts else 0
    validity = (
        pa.concat_tables(price_validity)
        .group_by("item_id")
        .aggregate([("valid_min", "min"), ("valid_max", "max")])
    )
    mixed = _count(
        pc.and_(pc.equal(validity["valid_min_min"], 0), pc.equal(validity["valid_max_max"], 1))
    )
    with_item = totals["events_with_item_id"]
    return {
        "events": n,
        "events_with_item_id": with_item,
        "events_with_user_id": totals["events_with_user_id"],
        "rows_item_id_null": n - with_item,
        "rows_user_id_null": n - totals["events_with_user_id"],
        "unique_items": len(pc.unique(pa.chunked_array(items, pa.int64()))),
        "unique_users": len(pc.unique(pa.chunked_array(users, pa.int64()))),
        "sessions_user_session": pa.concat_tables(sessions)
        .group_by(["user_id", "session_id"])
        .aggregate([])
        .num_rows,
        "sequences_user_sequence": pa.concat_tables(sequences)
        .group_by(["user_id", "sequence_id"])
        .aggregate([])
        .num_rows,
        "rows_invalid_session_key": totals["rows_invalid_session_key"],
        "rows_invalid_sequence_key": totals["rows_invalid_sequence_key"],
        "events_per_file": per_file,
        "events_per_stime_month": dict(sorted(per_month.items())),
        "events_per_item": numeric_summary(per_item),
        "top1pct_items_event_share": _ratio(sum(sorted_counts[:top]), with_item),
        "missing_rate": {c: _ratio(nulls[c], n) for c in EDA_COLUMNS},
        "label_counts": labels,
        "price_counts": {
            "valid": totals["price_valid"],
            "null": totals["price_null"],
            "nan": totals["price_nan"],
            "posinf": totals["price_posinf"],
            "neginf": totals["price_neginf"],
            "nonpositive_finite": totals["price_nonpositive_finite"],
        },
        "price_valid_summary": numeric_summary(pa.chunked_array(prices, pa.float64())),
        "items_with_price_change": _n_changed(change_pairs["price"], "price"),
        "items_with_valid_and_invalid_price": mixed,
        "items_with_attr_change": {c: _n_changed(change_pairs[c], c) for c in ATTR_KEY_COLUMNS},
        "definitions": {
            "price_change": "有効価格（有限・0 より大きい）の異なり数が 2 以上の商品",
            "duplicates": "シャード内のイベントキー重複は quality.duplicate_events_within_shard、"
            "全シャード横断の完全重複の除去数は recommendation."
            "duplicate_events_removed_across_shards_exact を参照",
        },
    }


def _count(mask: Any) -> int:
    return int(pc.sum(pc.cast(pc.fill_null(mask, False), pa.int64())).as_py() or 0)


def item_eda(items: pa.Table) -> dict[str, Any]:
    """価格予測用データ（分割済み、近似重複除外後）の集計。test は件数のみ."""
    out: dict[str, Any] = {}
    kept = items.filter(pc.invert(items["near_dup_excluded"]))
    for s in ("train", "valid", "test"):
        part = kept.filter(pc.equal(kept["split"], s))
        entry: dict[str, Any] = {"items": part.num_rows}
        if s != "test":
            entry["label_price"] = numeric_summary(part["label_price"])
            entry["price_band"] = dict(
                sorted(Counter(price_band(p) for p in part["label_price"].to_pylist()).items())
            )
            entry["item_condition_id"] = dict(
                sorted(
                    Counter(
                        "null" if v is None else str(v)
                        for v in part["item_condition_id"].to_pylist()
                    ).items()
                )
            )
        out[s] = entry
    out["note"] = "test は件数のみ（教師ラベルの統計は train・valid のみ）"
    return out


def build_eda(
    shards: list[tuple[str, Path]],
    items: pa.Table | None,
    price_stats: dict[str, Any] | None,
    split_record: dict[str, Any] | None,
    rec_stats: dict[str, Any] | None,
    quality: dict[str, Any] | None,
    data_kind: str,
) -> dict[str, Any]:
    return {
        "data_kind": data_kind,
        "note": "集計値のみ。合成データの結果は MerRec の実測値ではない"
        if data_kind == "synthetic"
        else "集計値のみ",
        "events": event_eda(shards),
        "quality": None
        if quality is None
        else {k: v for k, v in quality.items() if k not in ("policies",)},
        "price_items": None if items is None else item_eda(items),
        "price_preprocess": price_stats,
        "split": None if split_record is None else public_split_record(split_record),
        "recommendation": rec_stats,
    }
