"""出力ファイルを独立に読み直すリーク検証（ML00D1-R1-09）.

実装が生成した成功フラグ・保存済みのキーを信用せず、物理ファイル・実際の商品属性・元シャードから
再計算して照合する。例外は固定コード（InvariantError）のみで、個別の ID・商品名を含めない。

検査範囲:
  全件で検査する不変条件
    - 各分割ファイルの存在・読込・出力スキーマ（列名・順序・型、禁止列なし）
    - ファイル名と split 列の一致、UTC 時刻が分割期間内、item_id の一意性（ファイル内・分割横断）
    - 有効な教師ラベル、近似重複キー・厳格判定・除外フラグ・除外理由の再計算と一致
      （汎用タイトル閾値はサンプリング前の train 母集団のみから再計算）
    - 分割記録（split_record.json）の除外前後件数・サンプリング閾値・規模別件数と実ファイルの一致、
      sample_hash の再計算、サンプルの入れ子関係
    - 推薦イベント: スキーマ・禁止列・キーの欠損・event_id・仮名 ID の形式・完全重複・並び順・
      period の再計算・件数の整合（元シャードの有効イベント数を再集計）
  固定シードのサンプルで検査する条件（全件の二重処理はしない）
    - 由来行の照合（ラベル・属性・時刻・product_id が同じ元の行に由来する）
    - 最早観測条件（全取得シャードを横断し、その商品の最早時刻・価格の一意性・有効性・stime null の
      有無を再計算）。抽出は (split, source_file) の層ごとに item_id のハッシュ順で上位 N 件。
    - 除外商品の理由（無効価格・価格競合・stime null）の再計算（ハッシュ順で上位 N 件）
    - 推薦イベント: ハッシュ閾値で選んだ系列について、元シャードから再構成したイベント集合と照合
      （系列の欠落・イベントの複製・欠落を検出）
  限界: サンプル外の商品の由来・最早観測の誤りは検出できない場合がある（全件の不変条件は除く）。
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from . import fsutil, preprocess, split
from .config import PipelineConfig
from .quality import (
    InvariantError,
    check_price_invariants,
    read_shard,
    utc_scalar,
    verify_provenance_rows,
)
from .schema import (
    EVENT_IDS,
    FORBIDDEN_REC_OUTPUT_COLUMNS,
    PRICE_SPLIT_SCHEMA,
    REC_EVENTS_SCHEMA,
    REC_READ_COLUMNS,
    SchemaError,
    validate_output_schema,
    validate_price_output,
)

PRICE_FILES = {
    "train": "train.parquet",
    "valid": "valid.parquet",
    "test": "holdout/test.parquet",
}
PSEUDO_RE = re.compile(r"^[0-9a-f]{20}$")
REC_ORDER = ("user_pseudo_id", "sequence_id", "stime", "item_id", "event_id")
DEFAULT_PER_STRATUM = 50
DEFAULT_EXCLUDED_SAMPLE = 200
DEFAULT_REC_SEQUENCES = 500


def _hash(seed: int, namespace: str, key: str) -> float:
    digest = hashlib.blake2b(f"{seed}:{namespace}:{key}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big") / 2**64


def read_output(root: Path, path: Path) -> pa.Table:
    try:
        st = fsutil.regular_file_or_none(root, path)
    except fsutil.PathSafetyError:
        raise InvariantError("I_FILE_PATH") from None
    if st is None:
        raise InvariantError("I_FILE_MISSING")
    try:
        return pq.read_table(path)
    except (pa.ArrowException, OSError, ValueError):
        raise InvariantError("I_FILE_UNREADABLE") from None


# ---------------------------------------------------------------- 価格予測用（全件）


def load_price_files(root: Path, price_dir: Path) -> dict[str, pa.Table]:
    tables = {}
    for name, rel in PRICE_FILES.items():
        table = read_output(root, price_dir / rel)
        try:
            validate_price_output(table.schema, split=True)
        except SchemaError as e:
            raise InvariantError(
                "I_FORBIDDEN_COLUMNS" if e.code == "S_FORBIDDEN_COLUMNS" else "I_OUTPUT_SCHEMA"
            ) from None
        tables[name] = table
    return tables


def check_split_files(tables: dict[str, pa.Table], cfg: PipelineConfig) -> dict[str, Any]:
    """各ファイルを個別に検証する（ファイルと split 列・期間の一致、分割横断の item_id 重複）."""
    sp = cfg.splits
    bounds = {
        "train": (sp.train_start, sp.valid_start),
        "valid": (sp.valid_start, sp.test_start),
        "test": (sp.test_start, sp.test_end),
    }
    seen: set[int] = set()
    per_file = {}
    for name, table in tables.items():
        if table.num_rows and (table["split"].null_count or _n(pc.not_equal(table["split"], name))):
            raise InvariantError("I_SPLIT_FILE_MISMATCH")
        lo, hi = bounds[name]
        t = table["first_seen_utc"]
        if (
            t.null_count
            or _n(pc.less(t, utc_scalar(lo)))
            or _n(pc.greater_equal(t, utc_scalar(hi)))
        ):
            raise InvariantError("I_SPLIT_TIME_ORDER")
        ids = table["item_id"]
        if ids.null_count or pc.count_distinct(ids).as_py() != table.num_rows:
            raise InvariantError("I_ITEM_IN_MULTIPLE_ROWS")
        values = set(ids.to_pylist())
        if values & seen:
            raise InvariantError("I_ITEM_ACROSS_SPLITS")
        seen |= values
        per_file[name] = table.num_rows
    return per_file


def check_near_dup(items: pa.Table, cfg: PipelineConfig) -> dict[str, Any]:
    """保存済みの近似重複キー・フラグを信用せず、商品属性から再計算して照合する（全件）."""
    keys, strict, reasons, info = split.near_dup_assignments(
        items, cfg.generic_title_max_tokens, cfg.generic_title_min_count
    )
    if keys != items["near_dup_key"].to_pylist():
        raise InvariantError("I_NEAR_DUP_KEY_MISMATCH")
    if strict != items["near_dup_strict"].to_pylist():
        raise InvariantError("I_NEAR_DUP_KEY_MISMATCH")
    if (
        reasons != items["near_dup_reason"].to_pylist()
        or [r is not None for r in reasons] != items["near_dup_excluded"].to_pylist()
    ):
        raise InvariantError("I_NEAR_DUP_FLAG_MISMATCH")
    return {"recomputed_items": items.num_rows, "excluded": sum(r is not None for r in reasons)}


def check_split_record(
    items: pa.Table, out_of_period: pa.Table, record: Any, cfg: PipelineConfig
) -> dict[str, Any]:
    """分割記録と実ファイルの件数・サンプリングの一致（全件）."""
    if not isinstance(record, dict) or not isinstance(record.get("splits"), dict):
        raise InvariantError("I_SPLIT_RECORD")
    for s in split.SPLITS:
        part = items.filter(pc.equal(items["split"], s))
        kept = part.filter(pc.invert(part["near_dup_excluded"]))
        entry = record["splits"].get(s)
        if (
            not isinstance(entry, dict)
            or entry.get("items_before_near_dup") != part.num_rows
            or entry.get("items_after_near_dup") != kept.num_rows
        ):
            raise InvariantError("I_SPLIT_RECORD")
    if (
        record.get("out_of_period") != out_of_period.num_rows
        or record.get("items_input") != items.num_rows + out_of_period.num_rows
    ):
        raise InvariantError("I_SPLIT_RECORD")
    if items.num_rows and items["sample_hash"].to_pylist() != split.sample_hashes(
        items["item_id"].to_pylist(), cfg.data_seed
    ):
        raise InvariantError("I_SAMPLE_HASH")
    sampling = record.get("sampling")
    thresholds = split.sample_thresholds(items, cfg.sample_sizes)
    if not isinstance(sampling, dict) or sampling.get("thresholds") != thresholds:
        raise InvariantError("I_SAMPLE_RECORD")
    if sampling.get("per_split") != split.sample_split_counts(items, thresholds):
        raise InvariantError("I_SAMPLE_RECORD")
    previous: set[int] | None = None
    for name in ("dev", "main", "compare"):
        ids = set(split.select_sample(items, thresholds[name]["threshold"])["item_id"].to_pylist())
        if previous is not None and not previous <= ids:
            raise InvariantError("I_SAMPLE_NESTING")
        previous = ids
    return {"sample_sizes_checked": len(thresholds)}


# ---------------------------------------------------------------- 価格予測用（サンプル）


def verification_sample(items: pa.Table, seed: int, per_stratum: int) -> pa.Table:
    """(split, source_file) の層ごとに item_id のハッシュ順で上位 per_stratum 件（再現可能）."""
    if items.num_rows == 0:
        return items
    rows = items.select(["item_id", "split", "source_file"]).to_pylist()
    strata: dict[tuple[str, str], list[tuple[float, int]]] = {}
    for i, r in enumerate(rows):
        h = _hash(seed, "leak-verify-item", str(r["item_id"]))
        strata.setdefault((r["split"], r["source_file"]), []).append((h, i))
    chosen = sorted(i for v in strata.values() for _, i in sorted(v)[:per_stratum])
    return items.take(pa.array(chosen, pa.int64()))


def _observations(shards: list[tuple[str, Path]], ids: list[int]) -> dict[int, list[tuple]]:
    """対象商品の全取得シャードの観測 (stime, price) を集める（item_id での絞り込みのみ）."""
    out: dict[int, list[tuple]] = {i: [] for i in ids}
    if not ids:
        return out
    value_set = pa.array(ids, pa.int64())
    for _, path in sorted(shards):
        t = read_shard(path, ("item_id", "stime", "price"))
        t = t.filter(pc.fill_null(pc.is_in(t["item_id"], value_set=value_set), False))
        for r in t.to_pylist():
            out[r["item_id"]].append((r["stime"], r["price"]))
    return out


def _valid_price(p: Any) -> bool:
    return isinstance(p, float) and p == p and p not in (float("inf"), float("-inf")) and p > 0


def check_earliest(sample: pa.Table, shards: list[tuple[str, Path]]) -> int:
    """採用行が全取得シャード内で最早観測時刻の行であり、価格が一意・有効であることを確認する."""
    ids = sample["item_id"].to_pylist()
    obs = _observations(shards, ids)
    for r in sample.select(["item_id", "first_seen_utc", "label_price"]).to_pylist():
        rows = obs[r["item_id"]]
        if not rows or any(t is None for t, _ in rows):
            raise InvariantError("I_NOT_EARLIEST")
        earliest = min(t for t, _ in rows)
        prices = {p for t, p in rows if t == earliest}
        if earliest != r["first_seen_utc"]:
            raise InvariantError("I_NOT_EARLIEST")
        if len(prices) != 1 or not all(_valid_price(p) for p in prices):
            raise InvariantError("I_EARLIEST_PRICE")
        if prices != {r["label_price"]}:
            raise InvariantError("I_EARLIEST_PRICE")
    return len(ids)


def check_excluded_reasons(
    excluded: pa.Table, shards: list[tuple[str, Path]], seed: int, limit: int
) -> int:
    """除外商品の理由を元シャードから再計算する（ハッシュ順で上位 limit 件）."""
    if excluded.num_rows == 0:
        return 0
    rows = excluded.to_pylist()
    rows.sort(key=lambda r: _hash(seed, "leak-verify-excluded", str(r["item_id"])))
    rows = rows[:limit]
    obs = _observations(shards, [r["item_id"] for r in rows])
    for r in rows:
        o = obs[r["item_id"]]
        if not o:
            raise InvariantError("I_EXCLUSION_REASON")
        if r["reason"] == "stime_null_rows_present":
            ok = any(t is None for t, _ in o)
        else:
            if any(t is None for t, _ in o):
                raise InvariantError("I_EXCLUSION_REASON")
            earliest = min(t for t, _ in o)
            prices = [p for t, p in o if t == earliest]
            invalid = not all(_valid_price(p) for p in prices)
            if r["reason"] == "earliest_price_invalid":
                ok = invalid
            elif r["reason"] == "earliest_price_conflict":
                ok = not invalid and len(set(prices)) > 1
            else:
                ok = False
        if not ok:
            raise InvariantError("I_EXCLUSION_REASON")
    return len(rows)


# ---------------------------------------------------------------- 推薦評価用


def _n(mask: Any) -> int:
    return int(pc.sum(pc.cast(pc.fill_null(mask, False), pa.int64())).as_py() or 0)


def check_rec_events(events: pa.Table, stats: Any, splits: Any) -> dict[str, Any]:
    """実際の出力行のスキーマ・キー・重複・並び順・period・件数の整合（全件）."""
    try:
        validate_output_schema(events.schema, REC_EVENTS_SCHEMA, FORBIDDEN_REC_OUTPUT_COLUMNS)
    except SchemaError as e:
        raise InvariantError(
            "I_RAW_USER_ID" if e.code == "S_FORBIDDEN_COLUMNS" else "I_REC_SCHEMA"
        ) from None
    if not isinstance(stats, dict):
        raise InvariantError("I_REC_STATS")
    for col in ("user_pseudo_id", "sequence_id", "session_id", "stime", "item_id", "event_id"):
        if events[col].null_count:
            raise InvariantError("I_REC_NULL_KEY")
    if events.num_rows:
        if _n(pc.invert(pc.is_in(events["event_id"], value_set=pa.array(EVENT_IDS)))):
            raise InvariantError("I_REC_EVENT_ID")
        for col in ("session_id", "sequence_id"):
            if _n(pc.equal(pc.utf8_trim_whitespace(events[col]), "")):
                raise InvariantError("I_REC_NULL_KEY")
        if _n(pc.invert(pc.match_substring_regex(events["user_pseudo_id"], PSEUDO_RE.pattern))):
            raise InvariantError("I_REC_PSEUDO_ID")
    dedup_cols = [c for c in REC_EVENTS_SCHEMA.names if c not in ("source_file", "period")]
    distinct = events.group_by(dedup_cols, use_threads=False).aggregate([]).num_rows
    if distinct != events.num_rows:
        raise InvariantError("I_REC_DUPLICATE")
    order = pc.sort_indices(events, sort_keys=[(c, "ascending") for c in REC_ORDER])
    if order.to_pylist() != list(range(events.num_rows)):
        raise InvariantError("I_REC_ORDER")
    if events.num_rows and not events["period"].equals(preprocess._period(events["stime"], splits)):
        raise InvariantError("I_REC_PERIOD")
    try:
        consistent = (
            stats["events_output"] == events.num_rows
            and stats["events_selected"] - stats["duplicate_events_removed"] == events.num_rows
            and stats["events_valid"] - stats["events_dropped_by_sequence_sampling"]
            == stats["events_selected"]
            and stats["events_read"] - stats["rows_invalid_key"] == stats["events_valid"]
        )
    except (KeyError, TypeError):
        raise InvariantError("I_REC_STATS") from None
    if not consistent:
        raise InvariantError("I_EVENT_HISTORY_LOST")
    return {"events": events.num_rows}


def _raw_valid_events(
    shards: list[tuple[str, Path]], key: bytes, cfg: PipelineConfig
) -> tuple[int, int, list[dict[str, Any]]]:
    """元シャードから有効イベントを独立に再抽出する（件数・系列抽出・仮名化を再計算）."""
    read = valid = 0
    rows: list[dict[str, Any]] = []
    for _, path in sorted(shards):
        t = read_shard(path, REC_READ_COLUMNS)
        read += t.num_rows
        for r in t.to_pylist():
            if (
                r["user_id"] is None
                or r["item_id"] is None
                or r["stime"] is None
                or r["event_id"] not in EVENT_IDS
                or not (r["session_id"] or "").strip()
                or not (r["sequence_id"] or "").strip()
            ):
                continue
            valid += 1
            if (
                cfg.sequence_fraction < 1.0
                and preprocess.stable_unit_hash(
                    cfg.data_seed, "sequence", f"{r['user_id']}:{r['sequence_id']}"
                )
                >= cfg.sequence_fraction
            ):
                continue
            r = dict(r)
            r["user_pseudo_id"] = preprocess.pseudonymize(key, r.pop("user_id"))
            rows.append(r)
    return read, valid, rows


def check_rec_against_source(
    events: pa.Table,
    stats: dict[str, Any],
    shards: list[tuple[str, Path]],
    key: bytes,
    cfg: PipelineConfig,
    n_sequences: int = DEFAULT_REC_SEQUENCES,
) -> dict[str, Any]:
    """元シャードとの照合: 有効イベント数（全件）と、サンプル系列のイベント集合（固定シード）."""
    read, valid, raw = _raw_valid_events(shards, key, cfg)
    if stats.get("events_read") != read or stats.get("events_valid") != valid:
        raise InvariantError("I_EVENT_HISTORY_LOST")
    out_keys = {
        (r["user_pseudo_id"], r["sequence_id"])
        for r in events.select(["user_pseudo_id", "sequence_id"]).to_pylist()
    }
    raw_keys = {(r["user_pseudo_id"], r["sequence_id"]) for r in raw}
    rate = min(1.0, n_sequences / max(1, len(raw_keys)))

    def sampled(k: tuple[str, str]) -> bool:
        return _hash(cfg.data_seed, "leak-verify-seq", f"{k[0]}:{k[1]}") < rate

    cols = [c for c in REC_EVENTS_SCHEMA.names if c not in ("source_file", "period")]

    def norm(r: dict[str, Any]) -> tuple:
        return tuple(preprocess._typed(r[c])[-1] if r[c] is not None else None for c in cols)

    expected = {norm(r) for r in raw if sampled((r["user_pseudo_id"], r["sequence_id"]))}
    got_rows = [
        norm(r)
        for r in events.select(cols).to_pylist()
        if sampled((r["user_pseudo_id"], r["sequence_id"]))
    ]
    if len(got_rows) != len(set(got_rows)):
        raise InvariantError("I_REC_DUPLICATE")
    if set(got_rows) != expected:
        raise InvariantError("I_EVENT_HISTORY_LOST")
    if {k for k in out_keys if sampled(k)} != {k for k in raw_keys if sampled(k)}:
        raise InvariantError("I_EVENT_HISTORY_LOST")
    return {"sequences_sampled": sum(1 for k in raw_keys if sampled(k)), "sample_rate": rate}


# ---------------------------------------------------------------- 全体


def run_price_checks(
    root: Path,
    price_dir: Path,
    interim_dir: Path,
    shards: list[tuple[str, Path]],
    record: Any,
    cfg: PipelineConfig,
    per_stratum: int = DEFAULT_PER_STRATUM,
) -> dict[str, Any]:
    tables = load_price_files(root, price_dir)
    per_file = check_split_files(tables, cfg)
    items = pa.concat_tables([tables[s] for s in split.SPLITS]).cast(PRICE_SPLIT_SCHEMA)
    order = pc.sort_indices(items, sort_keys=[("item_id", "ascending")])
    items = items.take(order)
    invariants = check_price_invariants(items, cfg.splits)
    out_of_period = read_output(root, price_dir / "excluded_out_of_period.parquet")
    near_dup = check_near_dup(items, cfg)
    sampling = check_split_record(items, out_of_period, record, cfg)
    sample = verification_sample(items, cfg.data_seed, per_stratum)
    provenance = verify_provenance_rows(sample, dict(shards)) if sample.num_rows else 0
    earliest = check_earliest(sample, shards) if sample.num_rows else 0
    excluded = read_output(root, interim_dir / "price_excluded.parquet")
    reasons = check_excluded_reasons(excluded, shards, cfg.data_seed, DEFAULT_EXCLUDED_SAMPLE)
    by_split = Counter(sample["split"].to_pylist()) if sample.num_rows else Counter()
    return {
        "files": per_file,
        "invariants": invariants,
        "near_duplicate": near_dup,
        "sampling": sampling,
        "provenance_checked": provenance,
        "earliest_checked": earliest,
        "earliest_checked_by_split": dict(sorted(by_split.items())),
        "excluded_reasons_checked": reasons,
        "sample_method": f"(split, source_file) 層ごとに item_id のハッシュ順上位 {per_stratum} 件",
    }
