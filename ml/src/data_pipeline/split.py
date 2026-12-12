"""時系列分割・近似重複の除外・商品サンプリング（ML-01）.

実行順序（固定）:
  1. 価格予測用データ（1 行 1 商品、最早観測行）を入力とする
  2. first_seen_utc（UTC）で train / valid / test に分割。期間外は除外（out_of_period）
  3. 近似重複キーを計算（汎用タイトル判定は train のみから閾値を決める）
  4. train に存在するキーを valid・test から、残存 valid に存在するキーを test から除外
     （母集団全体で判定。サンプリングより前に行うため、サンプル規模に依存しない）
  5. 安定ハッシュで商品をサンプリング（開発 ⊂ 本実験 ⊂ 比較 の入れ子）。
     近似重複除外前の評価は「同じハッシュ閾値以下の全商品（除外商品を含む）」で行う
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from .config import Splits
from .preprocess import stable_unit_hash
from .quality import utc_scalar
from .schema import PRICE_SPLIT_SCHEMA

SPLITS = ("train", "valid", "test")
PRICE_BANDS = ((0, 10), (10, 25), (25, 50), (50, 100), (100, 250), (250, 500), (500, None))
_SYMBOLS = re.compile(r"[^\w\s]|_", re.UNICODE)
_SPACES = re.compile(r"\s+")


def normalize_title(title: str | None) -> str:
    """NFKC → 小文字化 → 記号除去 → 連続空白の圧縮（ML-00 実験計画 §1.2）."""
    if not title:
        return ""
    text = unicodedata.normalize("NFKC", title).lower()
    return _SPACES.sub(" ", _SYMBOLS.sub(" ", text)).strip()


def assign_splits(items: pa.Table, splits: Splits) -> tuple[pa.Table, pa.Table]:
    """first_seen_utc で分割を付与する。期間外（または null）は (item_id, reason) として返す."""
    t = items["first_seen_utc"]
    b = [
        utc_scalar(x)
        for x in (splits.train_start, splits.valid_start, splits.test_start, splits.test_end)
    ]
    label = pc.case_when(
        pc.make_struct(
            pc.fill_null(pc.and_(pc.greater_equal(t, b[0]), pc.less(t, b[1])), False),
            pc.fill_null(pc.and_(pc.greater_equal(t, b[1]), pc.less(t, b[2])), False),
            pc.fill_null(pc.and_(pc.greater_equal(t, b[2]), pc.less(t, b[3])), False),
        ),
        "train",
        "valid",
        "test",
        pa.scalar(None, pa.string()),
    )
    items = items.append_column("split", label)
    out = items.filter(pc.is_null(items["split"]))
    excluded = pa.table(
        {
            "item_id": out["item_id"],
            "reason": pa.array(["out_of_period"] * out.num_rows, pa.string()),
        }
    )
    return items.filter(pc.is_valid(items["split"])), excluded


def near_dup_keys(
    items: pa.Table, max_tokens: int, generic_min_count: int
) -> tuple[list[str], list[bool], dict[str, Any]]:
    """近似重複キーと厳格キー適用の有無を返す.

    基本キー: (正規化タイトル, c2_id（欠損時 c1_id）, brand_id)
    厳格キー（item_condition_id と size_id を追加）: 正規化タイトルが max_tokens 以下、
    train 内の同一正規化タイトル数が generic_min_count 以上、またはブランド欠損（brand_id 0/null）。
    厳格かどうかは基本キーの構成要素だけで決まるため、同じ基本キーの商品は同じ判定になる。
    """
    rows = items.select(
        ["name", "c1_id", "c2_id", "brand_id", "item_condition_id", "size_id", "split"]
    ).to_pylist()
    titles = [normalize_title(r["name"]) for r in rows]
    train_counts = Counter(t for t, r in zip(titles, rows, strict=True) if r["split"] == "train")
    keys, strict_flags = [], []
    for title, r in zip(titles, rows, strict=True):
        cat = r["c2_id"] if r["c2_id"] is not None else r["c1_id"]
        brand = r["brand_id"]
        strict = (
            len(title.split()) <= max_tokens
            or train_counts.get(title, 0) >= generic_min_count
            or brand in (0, None)
        )
        parts: list[Any] = [title, cat, brand]
        if strict:
            parts += [r["item_condition_id"], r["size_id"]]
        raw = repr(("S" if strict else "B", *parts)).encode()
        keys.append(hashlib.blake2b(raw, digest_size=12).hexdigest())
        strict_flags.append(strict)
    info = {
        "generic_title_max_tokens": max_tokens,
        "generic_title_min_count": generic_min_count,
        "generic_titles_in_train": sum(c >= generic_min_count for c in train_counts.values()),
        "strict_key_items": sum(strict_flags),
    }
    return keys, strict_flags, info


def near_dup_assignments(
    items: pa.Table, max_tokens: int, generic_min_count: int
) -> tuple[list[str], list[bool], list[str | None], dict[str, Any]]:
    """商品属性と分割から近似重複キー・厳格判定・除外理由を計算する（保存値を参照しない）.

    リーク検証（leakcheck.py）も、保存済みのキーやフラグではなく、この関数で実際の商品属性から
    再計算した結果と出力を照合する。汎用タイトルの閾値は入力中の train
    （サンプリング前の母集団）のみで
    決まる。
    """
    keys, strict, info = near_dup_keys(items, max_tokens, generic_min_count)
    split = items["split"].to_pylist()
    train_keys = {k for k, s in zip(keys, split, strict=True) if s == "train"}
    reasons: list[str | None] = []
    for k, s in zip(keys, split, strict=True):
        if s in ("valid", "test") and k in train_keys:
            reasons.append("near_dup_of_train")
        else:
            reasons.append(None)
    valid_kept = {
        k for k, s, r in zip(keys, split, reasons, strict=True) if s == "valid" and r is None
    }
    for i, (k, s) in enumerate(zip(keys, split, strict=True)):
        if s == "test" and reasons[i] is None and k in valid_kept:
            reasons[i] = "near_dup_of_valid"
    return keys, strict, reasons, info


def apply_near_dup(
    items: pa.Table, max_tokens: int, generic_min_count: int
) -> tuple[pa.Table, dict]:
    keys, strict, reasons, info = near_dup_assignments(items, max_tokens, generic_min_count)
    items = items.append_column("near_dup_key", pa.array(keys, pa.string()))
    items = items.append_column("near_dup_strict", pa.array(strict, pa.bool_()))
    items = items.append_column(
        "near_dup_excluded", pa.array([r is not None for r in reasons], pa.bool_())
    )
    items = items.append_column("near_dup_reason", pa.array(reasons, pa.string()))
    group_sizes = Counter(Counter(keys).values())
    info["group_size_distribution"] = _bucket_sizes(group_sizes)
    info["excluded_strict_key"] = sum(
        1 for r, st in zip(reasons, strict, strict=True) if r is not None and st
    )
    return items, info


def _bucket_sizes(group_sizes: Counter) -> dict[str, int]:
    buckets = {"1": 0, "2": 0, "3-5": 0, "6-10": 0, "11-50": 0, "51+": 0}
    for size, n in group_sizes.items():
        key = (
            "1"
            if size == 1
            else "2"
            if size == 2
            else "3-5"
            if size <= 5
            else "6-10"
            if size <= 10
            else "11-50"
            if size <= 50
            else "51+"
        )
        buckets[key] += n
    return buckets


def price_band(price: float) -> str:
    for lo, hi in PRICE_BANDS:
        if hi is None or price < hi:
            return f"{lo}-{hi}" if hi is not None else f"{lo}+"
    return "unknown"  # pragma: no cover


def _distribution(items: pa.Table, column: str) -> dict[str, int]:
    values = items[column].to_pylist()
    return dict(sorted(Counter("null" if v is None else str(v) for v in values).items()))


def split_report(items: pa.Table) -> dict[str, Any]:
    """分割・近似重複除外の前後件数と分布の変化（集計値のみ。c0 は ID で集計）."""
    report: dict[str, Any] = {}
    for s in SPLITS:
        part = items.filter(pc.equal(items["split"], s))
        kept = part.filter(pc.invert(part["near_dup_excluded"]))
        before, after = part.num_rows, kept.num_rows
        bands_before = Counter(price_band(p) for p in part["label_price"].to_pylist())
        bands_after = Counter(price_band(p) for p in kept["label_price"].to_pylist())
        report[s] = {
            "items_before_near_dup": before,
            "items_after_near_dup": after,
            "excluded": before - after,
            "excluded_rate": (before - after) / before if before else 0.0,
            "excluded_by_reason": dict(
                Counter(r for r in part["near_dup_reason"].to_pylist() if r is not None)
            ),
            "c0_id_before": _distribution(part, "c0_id"),
            "c0_id_after": _distribution(kept, "c0_id"),
            "price_band_before": dict(sorted(bands_before.items())),
            "price_band_after": dict(sorted(bands_after.items())),
        }
    return report


def sample_hashes(item_ids: list[int], seed: int) -> list[float]:
    return [stable_unit_hash(seed, "item", str(i)) for i in item_ids]


def add_sample_hash(items: pa.Table, seed: int) -> pa.Table:
    hashes = sample_hashes(items["item_id"].to_pylist(), seed)
    return items.append_column("sample_hash", pa.array(hashes, pa.float64()))


def sample_split_counts(items: pa.Table, thresholds: dict[str, dict[str, Any]]) -> dict:
    """サンプル規模別・分割別の件数・割合・除外前後の評価分母（P01）.

    after: 近似重複除外後（学習・評価に使う集合）。before: 同じハッシュ閾値以下の全商品
    （近似重複で除外された商品を含む。除外前の評価の分母）。0 件の分割は warnings に記録する。
    不足を理由にシードや閾値を変更しない（test を見て調整しない）。
    """
    out: dict[str, Any] = {}
    for name, th in thresholds.items():
        after = select_sample(items, th["threshold"])
        before = select_sample(items, th["threshold"], after_near_dup=False)
        counts = {s: _n_split(after, s) for s in SPLITS}
        total = sum(counts.values())
        out[name] = {
            "items_after_near_dup": counts,
            "split_ratio_after_near_dup": {
                s: (counts[s] / total if total else None) for s in SPLITS
            },
            "eval_denominator_before_near_dup": {s: _n_split(before, s) for s in ("valid", "test")},
            "eval_denominator_after_near_dup": {s: counts[s] for s in ("valid", "test")},
            "warnings": [f"empty_split:{s}" for s in SPLITS if counts[s] == 0]
            + (["insufficient_sample"] if th.get("insufficient") else []),
        }
    return out


def _n_split(items: pa.Table, split: str) -> int:
    if items.num_rows == 0:
        return 0
    return int(pc.sum(pc.cast(pc.equal(items["split"], split), pa.int64())).as_py() or 0)


def insufficiency(record: dict[str, Any]) -> list[str]:
    """学習・評価に使えない状態の理由（空データ・いずれかの分割が近似重複除外後に 0 件）."""
    reasons = []
    if record.get("items_input", 0) == 0:
        reasons.append("no_items")
    for s in SPLITS:
        if record["splits"][s]["items_after_near_dup"] == 0:
            reasons.append(f"empty_split:{s}")
    return reasons


def public_split_record(record: dict[str, Any]) -> dict[str, Any]:
    """通常の CLI 出力・EDA 用の表示版（P07）: test の詳細分布（価格帯・カテゴリ）を含めない.

    test は件数と近似重複の除外件数のみを表示する。内部の split_record.json は品質検証用に
    全項目を保持する。
    """
    view = json.loads(json.dumps(record))
    for s in ("test",):
        entry = view["splits"].get(s, {})
        for key in ("c0_id_before", "c0_id_after", "price_band_before", "price_band_after"):
            entry.pop(key, None)
        entry["note"] = "test の詳細分布は内部記録のみ（通常出力では件数のみ）"
    return view


def sample_thresholds(items: pa.Table, sizes: dict[str, int]) -> dict[str, dict[str, Any]]:
    """近似重複除外後の商品から、ハッシュ値の小さい順に N 件となる閾値を求める（入れ子）."""
    kept = sorted(items.filter(pc.invert(items["near_dup_excluded"]))["sample_hash"].to_pylist())
    out = {}
    for name, n in sizes.items():
        if not kept:
            out[name] = {"requested": n, "available": 0, "threshold": None, "insufficient": True}
            continue
        idx = min(n, len(kept)) - 1
        out[name] = {
            "requested": n,
            "available": len(kept),
            "threshold": kept[idx],
            "insufficient": len(kept) < n,
        }
    return out


def select_sample(
    items: pa.Table, threshold: float | None, after_near_dup: bool = True
) -> pa.Table:
    """閾値以下の商品を返す。after_near_dup=False は除外前の評価用（除外商品を含む）."""
    if threshold is None:
        return items.slice(0, 0)
    mask = pc.less_equal(items["sample_hash"], threshold)
    if after_near_dup:
        mask = pc.and_(mask, pc.invert(items["near_dup_excluded"]))
    return items.filter(mask)


def split_items(
    items: pa.Table,
    splits: Splits,
    seed: int,
    sizes: dict[str, int],
    max_tokens: int,
    generic_min_count: int,
) -> tuple[pa.Table, pa.Table, dict[str, Any]]:
    """分割・近似重複・サンプリングをまとめて実行する。戻り値: (分割済み, 期間外除外, 記録)."""
    in_period, out_of_period = assign_splits(items, splits)
    marked, nd_info = apply_near_dup(in_period, max_tokens, generic_min_count)
    marked = add_sample_hash(marked, seed).cast(PRICE_SPLIT_SCHEMA)
    thresholds = sample_thresholds(marked, sizes)
    record = {
        "items_input": items.num_rows,
        "out_of_period": out_of_period.num_rows,
        "near_duplicate": nd_info,
        "splits": split_report(marked),
        "sampling": {
            "seed": seed,
            "hash": "blake2b(f'{seed}:item:{item_id}', digest_size=8) / 2**64",
            "thresholds": thresholds,
            "per_split": sample_split_counts(marked, thresholds),
        },
    }
    record["insufficient"] = insufficiency(record)
    record["data_status"] = "insufficient" if record["insufficient"] else "ok"
    return marked, out_of_period, record
