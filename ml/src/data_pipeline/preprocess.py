"""共通前処理: 価格予測用（1 行 1 商品）と推薦評価用（1 行 1 イベント）の生成.

全イベントを一括で読み込まず、シャード単位で必要列のみを読み込む。最早観測時刻は
全取得シャードを通じて決定する（2 パス: ①各シャードの item_id ごとの最小 stime を集約し全体の
最小値を確定 → ②各シャードから全体の最小時刻に一致する行のみを抽出）。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import math
import os
import secrets
import stat
from collections import Counter
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from . import fsutil
from .quality import UTC_US, read_shard, valid_price_mask
from .schema import (
    ATTR_KEY_COLUMNS,
    EVENT_IDS,
    PRICE_FEATURE_COLUMNS,
    PRICE_ITEMS_SCHEMA,
    PRICE_READ_COLUMNS,
    REC_EVENTS_SCHEMA,
    REC_READ_COLUMNS,
    REC_SNAPSHOT_COLUMNS,
)

KEY_BYTES = 32
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# 同一価格の最早観測行が複数ある場合に、採用する属性を最終決定する列（特徴量 + 管理属性）
TIEBREAK_COLUMNS = (*PRICE_FEATURE_COLUMNS, "product_id")

EXCLUSION_REASONS = (
    "stime_null_rows_present",
    "earliest_price_invalid",
    "earliest_price_conflict",
)


def write_parquet_atomic(table: pa.Table, path: Path, root: Path | None = None) -> None:
    """Parquet を原子的に書き込む（一意な一時ファイル → fsync → os.replace）.

    root を渡すと root から保存先までにシンボリックリンクがないことを確認する。
    """
    path = Path(path)
    if root is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        root = path.parent
    fsutil.atomic_write_with(Path(root), path, lambda tmp: pq.write_table(table, tmp))


def stable_unit_hash(seed: int, namespace: str, key: str) -> float:
    """プロセスに依存しない [0, 1) のハッシュ値（blake2b、組み込み hash() は使わない）."""
    digest = hashlib.blake2b(f"{seed}:{namespace}:{key}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big") / 2**64


# ---------------------------------------------------------------- 価格予測用


def _first_seen_per_item(shards: list[tuple[str, Path]]) -> tuple[pa.Table, int, int]:
    """パス 1: 全シャードを通じた item_id ごとの最小 stime・行数・stime null 行数."""
    partials = []
    events = item_null = 0
    for _, path in shards:
        t = read_shard(path, ("item_id", "stime"))
        events += t.num_rows
        item_null += t["item_id"].null_count
        t = t.filter(pc.is_valid(t["item_id"]))
        t = t.append_column("stime_null", pc.cast(pc.is_null(t["stime"]), pa.int64()))
        partials.append(
            t.group_by("item_id").aggregate(
                [("stime", "min"), ("stime_null", "sum"), ([], "count_all")]
            )
        )
    if not partials:
        empty = pa.table(
            {
                "item_id": pa.array([], pa.int64()),
                "first_seen_utc": pa.array([], UTC_US),
                "n_rows_total": pa.array([], pa.int64()),
                "stime_null_rows": pa.array([], pa.int64()),
            }
        )
        return empty, 0, 0
    merged = (
        pa.concat_tables(partials)
        .group_by("item_id")
        .aggregate([("stime_min", "min"), ("stime_null_sum", "sum"), ("count_all", "sum")])
    )
    first = pa.table(
        {
            "item_id": merged["item_id"],
            "first_seen_utc": pc.cast(merged["stime_min_min"], UTC_US),
            "n_rows_total": merged["count_all_sum"],
            "stime_null_rows": merged["stime_null_sum_sum"],
        }
    )
    return first, events, item_null


def _attr_key(row: dict[str, Any], columns: tuple[str, ...]) -> str:
    return json.dumps(
        {c: ("" if row[c] is None else row[c]) for c in columns},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _typed(value: Any) -> list[Any]:
    """型と値を区別する正規化表現（null と空文字・数値と文字列を混同しない）."""
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, int):
        return ["int", value]
    if isinstance(value, float):
        if math.isnan(value):
            return ["float", "nan"]
        return ["float", value.hex()]
    if isinstance(value, str):
        return ["str", value]
    if isinstance(value, dt.datetime):
        return ["ts", value.isoformat()]
    raise TypeError("unsupported value type")


def typed_key(row: dict[str, Any], columns: tuple[str, ...]) -> str:
    """列順固定の型付き JSON（行順・シャード順に依存しない補助キー）."""
    return json.dumps(
        [[c, _typed(row[c])] for c in columns],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _choose_row(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """同一価格・属性競合時の決定規則（行順・シャード順・処理順に依存しない）.

    第 1 キー: ML-00 実験計画 §1.1 の属性 JSON（None→""、キー順固定）の辞書順最小
      （承認済み・維持）。
    第 2 キー（第 1 キーが同値の場合のみ）: 全特徴量列と product_id の**型付き** JSON の辞書順最小。
      null と空文字・数値と文字列を区別するため、第 1 キーで同値になる color=None と color="" も
      必ずどちらか一方に決まる（型タグ "null" < "str" の文字列比較で None 側が採用される）。
    第 3 キー: (source_file, source_row)。第 2 キーまで同値の行は、特徴量・管理属性・ラベル・時刻が
      完全に同一の「意味的に同一の行」であり、物理的な由来位置（由来列）のみが異なる。この場合
      採用される属性は入力順に依存せず、由来列だけが辞書順最小の位置を指す。
    """
    return min(
        rows,
        key=lambda r: (
            _attr_key(r, ATTR_KEY_COLUMNS),
            typed_key(r, TIEBREAK_COLUMNS),
            r["source_file"],
            r["source_row"],
        ),
    )


def build_price_items(shards: list[tuple[str, Path]]) -> tuple[pa.Table, pa.Table, dict]:
    """取得サンプル内の最早観測価格（USD）を教師ラベルとする 1 行 1 商品のデータを生成する.

    shards: (ラベル, パス) のリスト。ラベルは公開されているシャードの相対パス等。
    戻り値: (採用商品, 除外商品（item_id と理由のみ）, 段階別件数)
    """
    shards = sorted(shards)
    first, events, item_null = _first_seen_per_item(shards)
    stats: dict[str, Any] = {
        "events_read": events,
        "rows_item_id_null": item_null,
        "items_total": first.num_rows,
    }
    has_null = pc.greater(first["stime_null_rows"], 0)
    excluded = [
        pa.table(
            {
                "item_id": first.filter(has_null)["item_id"],
                "reason": pa.array(["stime_null_rows_present"] * _n(has_null), pa.string()),
            }
        )
    ]
    first = first.filter(pc.invert(has_null)).drop_columns(["stime_null_rows"])

    # パス 2: 全体の最小時刻に一致する候補行のみを各シャードから抽出
    candidates = []
    for label, path in shards:
        t = read_shard(path, PRICE_READ_COLUMNS)
        t = t.append_column("source_row", pa.array(range(t.num_rows), pa.int64()))
        t = t.filter(pc.and_(pc.is_valid(t["item_id"]), pc.is_valid(t["stime"])))
        t = t.join(first.select(["item_id", "first_seen_utc"]), keys="item_id")
        t = t.filter(pc.equal(t["stime"], t["first_seen_utc"]))
        t = t.append_column("source_file", pa.array([label] * t.num_rows, pa.string()))
        candidates.append(t.drop_columns(["first_seen_utc"]))
    cand = (
        pa.concat_tables(candidates)
        if candidates
        else pa.table({"item_id": pa.array([], pa.int64())})
    )
    if cand.num_rows == 0:
        # 空データ・全件除外でも通常時と同じスキーマで返す（R1-11）
        stats.update({r: 0 for r in EXCLUSION_REASONS[1:]})
        stats.update({"attr_conflict": 0, "items_with_multiple_events": 0, "items_output": 0})
        exc = pa.concat_tables(excluded).cast(EXCLUDED_SCHEMA)
        stats["stime_null_rows_present"] = exc.num_rows
        if exc.num_rows != stats["items_total"]:
            raise RuntimeError("item count mismatch")  # 実装の不変条件
        return PRICE_ITEMS_SCHEMA.empty_table(), exc, stats

    cand = cand.append_column("price_ok", pc.cast(valid_price_mask(cand["price"]), pa.int64()))
    agg = cand.group_by("item_id").aggregate(
        [([], "count_all"), ("price_ok", "min"), ("price", "count_distinct")]
    )
    bad_price = pc.equal(agg["price_ok_min"], 0)
    conflict = pc.and_(pc.invert(bad_price), pc.greater(agg["price_count_distinct"], 1))
    for reason, mask in (
        ("earliest_price_invalid", bad_price),
        ("earliest_price_conflict", conflict),
    ):
        excluded.append(
            pa.table(
                {
                    "item_id": agg.filter(mask)["item_id"],
                    "reason": pa.array([reason] * _n(mask), pa.string()),
                }
            )
        )
    keep = agg.filter(pc.invert(pc.or_(bad_price, conflict)))
    single_ids = keep.filter(pc.equal(keep["count_all"], 1))["item_id"]
    multi_ids = keep.filter(pc.greater(keep["count_all"], 1))["item_id"]
    single = cand.filter(pc.is_in(cand["item_id"], value_set=single_ids.combine_chunks()))
    single = single.append_column("attr_conflict", pa.array([False] * single.num_rows, pa.bool_()))
    single = single.append_column("n_candidate_rows", pa.array([1] * single.num_rows, pa.int64()))

    multi_rows = cand.filter(
        pc.is_in(cand["item_id"], value_set=multi_ids.combine_chunks())
    ).to_pylist()
    groups: dict[int, list[dict[str, Any]]] = {}
    for r in multi_rows:
        groups.setdefault(r["item_id"], []).append(r)
    chosen = []
    conflicts = 0
    for item_id in sorted(groups):
        rows = groups[item_id]
        chosen_row = dict(_choose_row(rows))
        # 型付きキーで比較する（null と空文字の違いも属性の違いとして attr_conflict に反映）
        is_conflict = len({typed_key(r, TIEBREAK_COLUMNS) for r in rows}) > 1
        conflicts += is_conflict
        chosen_row["attr_conflict"] = is_conflict
        chosen_row["n_candidate_rows"] = len(rows)
        chosen.append(chosen_row)
    nullable = pa.schema([f.with_nullable(True) for f in single.schema])
    single = single.cast(nullable)
    multi = pa.Table.from_pylist(chosen, schema=nullable) if chosen else single.slice(0, 0)

    items = pa.concat_tables([single, multi]).drop_columns(["price_ok"])
    items = items.join(first.select(["item_id", "n_rows_total"]), keys="item_id")
    items = items.rename_columns(
        [
            "label_price" if c == "price" else "first_seen_utc" if c == "stime" else c
            for c in items.column_names
        ]
    )
    order = [
        "item_id",
        "label_price",
        "first_seen_utc",
        *PRICE_FEATURE_COLUMNS,
        "product_id",
        "source_file",
        "source_row",
        "n_rows_total",
        "n_candidate_rows",
        "attr_conflict",
    ]
    items = items.select(order).sort_by("item_id").cast(PRICE_ITEMS_SCHEMA)
    exc = pa.concat_tables(excluded).cast(EXCLUDED_SCHEMA).sort_by("item_id")
    reasons = Counter(exc["reason"].to_pylist())
    stats.update({r: reasons.get(r, 0) for r in EXCLUSION_REASONS})
    stats["attr_conflict"] = conflicts
    stats["items_with_multiple_events"] = _n(pc.greater(items["n_rows_total"], 1))
    stats["items_output"] = items.num_rows
    if items.num_rows + exc.num_rows != stats["items_total"]:
        raise RuntimeError("item count mismatch")  # 実装の不変条件
    return items, exc, stats


def _n(mask: Any) -> int:
    return int(pc.sum(pc.cast(mask, pa.int64())).as_py() or 0)


EXCLUDED_SCHEMA = pa.schema([pa.field("item_id", pa.int64()), pa.field("reason", pa.string())])


# ---------------------------------------------------------------- 推薦評価用


class KeyFileError(Exception):
    """仮名化鍵の異常（固定コードのみ。鍵の値・パスは保持しない）."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


KEY_ERRORS = {
    "K_MISSING": "仮名化鍵がありません",
    "K_MISSING_WITH_OUTPUTS": "推薦評価用データがあるのに仮名化鍵がありません"
    "（新しい鍵は自動生成しません。"
    "README の鍵紛失時の手順で関連生成物を削除してから再作成してください）",
    "K_PERMISSIONS": "仮名化鍵の権限・所有者が安全ではありません（0600・本人所有が必要）",
    "K_INVALID": "仮名化鍵が壊れています（32 バイトの通常ファイルではありません）",
    "K_UNREADABLE": "仮名化鍵を読み込めません",
    "K_PATH": "仮名化鍵の保存先がシンボリックリンクを含むか、許可範囲外です",
}


def load_key(root: Path, path: Path, *, create: bool, outputs_exist: bool) -> bytes:
    """仮名化用の秘密鍵（正確に 32 バイト、権限 0600、本人所有）を読む。値は出力しない.

    鍵がない場合、create=True かつ推薦評価用の生成物が存在しないときだけ新規に作成する。
    生成物があるのに鍵が欠落している場合は、仮名 ID の対応が失われるため停止する
    （自動再生成しない）。
    """
    try:
        st = fsutil.regular_file_or_none(root, path)
    except fsutil.PathSafetyError:
        raise KeyFileError("K_PATH") from None
    if st is None:
        if not create:
            raise KeyFileError("K_MISSING")
        if outputs_exist:
            raise KeyFileError("K_MISSING_WITH_OUTPUTS")
        key = secrets.token_bytes(KEY_BYTES)
        try:
            fd = fsutil.open_new_file(root, path, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(key)
                f.flush()
                os.fsync(f.fileno())
            fsutil.fsync_dir(path.parent)
        except fsutil.PathSafetyError:
            raise KeyFileError("K_PATH") from None
        except OSError:
            raise KeyFileError("K_UNREADABLE") from None
        return key
    if stat.S_IMODE(st.st_mode) & 0o077 or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
        raise KeyFileError("K_PERMISSIONS")
    if st.st_size != KEY_BYTES:
        raise KeyFileError("K_INVALID")
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            key = f.read(KEY_BYTES + 1)
    except OSError:
        raise KeyFileError("K_UNREADABLE") from None
    if len(key) != KEY_BYTES:
        raise KeyFileError("K_INVALID")
    return key


def load_or_create_key(path: Path) -> bytes:
    """互換用: path の親ディレクトリを基準に load_key(create=True) を呼ぶ."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    root = path.parent.resolve()
    return load_key(root, root / path.name, create=True, outputs_exist=False)


def pseudonymize(key: bytes, user_id: int) -> str:
    return hmac.new(key, f"user:{user_id}".encode(), hashlib.sha256).hexdigest()[:20]


def build_rec_events(
    shards: list[tuple[str, Path]],
    key: bytes,
    seed: int,
    fraction: float,
    splits: Any,
) -> tuple[pa.Table, dict[str, Any]]:
    """系列単位で抽出した 1 行 1 イベントの推薦評価用データを生成する（商品単位に集約しない）."""
    shards = sorted(shards)
    parts = []
    stats: Counter[str] = Counter()
    per_file: dict[str, int] = {}
    for label, path in shards:
        t = read_shard(path, REC_READ_COLUMNS)
        stats["events_read"] += t.num_rows
        ok = pc.and_(
            pc.and_(pc.is_valid(t["user_id"]), pc.is_valid(t["item_id"])),
            pc.and_(
                pc.is_valid(t["stime"]), pc.is_in(t["event_id"], value_set=pa.array(EVENT_IDS))
            ),
        )
        for col in ("session_id", "sequence_id"):
            ok = pc.and_(ok, pc.fill_null(pc.not_equal(pc.utf8_trim_whitespace(t[col]), ""), False))
        ok = pc.fill_null(ok, False)
        stats["rows_invalid_key"] += t.num_rows - _n(ok)
        t = t.filter(ok)
        stats["events_valid"] += t.num_rows
        before_sampling = t.num_rows
        if fraction < 1.0:
            pairs = t.select(["user_id", "sequence_id"]).group_by(["user_id", "sequence_id"])
            pairs = pairs.aggregate([]).to_pylist()
            keep = [
                p
                for p in pairs
                if stable_unit_hash(seed, "sequence", f"{p['user_id']}:{p['sequence_id']}")
                < fraction
            ]
            sel = pa.Table.from_pylist(keep, schema=t.select(["user_id", "sequence_id"]).schema)
            t = t.join(sel, keys=["user_id", "sequence_id"], join_type="inner")
        stats["events_dropped_by_sequence_sampling"] += before_sampling - t.num_rows
        users = pc.unique(t["user_id"]).to_pylist()
        mapping = pa.table(
            {
                "user_id": pa.array(users, pa.int64()),
                "user_pseudo_id": pa.array([pseudonymize(key, u) for u in users], pa.string()),
            }
        )
        t = t.join(mapping, keys="user_id").drop_columns(["user_id"])
        t = t.append_column("source_file", pa.array([label] * t.num_rows, pa.string()))
        per_file[label] = t.num_rows
        parts.append(t)
    columns = [
        "user_pseudo_id",
        "sequence_id",
        "session_id",
        "sequence_length",
        "stime",
        "item_id",
        "event_id",
        *REC_SNAPSHOT_COLUMNS,
        "source_file",
    ]
    for k in (
        "events_read",
        "rows_invalid_key",
        "events_valid",
        "events_dropped_by_sequence_sampling",
    ):
        stats[k] += 0
    events = (
        pa.concat_tables(parts).select(columns)
        if parts
        else REC_EVENTS_SCHEMA.empty_table().select(columns)
    )
    selected = events.num_rows
    # 完全重複イベント（キー列と属性がすべて同一）を 1 件に集約。source_file は比較対象外。
    dedup_cols = [c for c in columns if c != "source_file"]
    deduped = events.group_by(dedup_cols, use_threads=False).aggregate([("source_file", "min")])
    deduped = deduped.rename_columns(
        [c if c != "source_file_min" else "source_file" for c in deduped.column_names]
    ).select(columns)
    deduped = deduped.append_column("period", _period(deduped["stime"], splits))
    deduped = deduped.cast(REC_EVENTS_SCHEMA)
    deduped = deduped.sort_by(
        [
            ("user_pseudo_id", "ascending"),
            ("sequence_id", "ascending"),
            ("stime", "ascending"),
            ("item_id", "ascending"),
            ("event_id", "ascending"),
        ]
    )
    stats["events_selected"] = selected
    stats["duplicate_events_removed"] = selected - deduped.num_rows
    stats["events_output"] = deduped.num_rows
    out: dict[str, Any] = dict(stats)
    # 定義: 全シャード横断で、出力の全列（source_file を除く）が一致するイベントを
    # 1 件に集約した数。
    # シャード内のイベントキー重複数（quality.json の duplicate_events_within_shard）とは別の指標。
    out["duplicate_events_removed_across_shards_exact"] = out["duplicate_events_removed"]
    out["sequence_fraction"] = fraction
    out["events_per_file"] = per_file
    out.update(sequence_stats(deduped))
    return deduped, out


def _period(stime: Any, splits: Any) -> pa.ChunkedArray:
    def ts(v: dt.datetime) -> pa.Scalar:
        return pa.scalar(v, type=UTC_US)

    lo, v, te, hi = (
        ts(splits.train_start),
        ts(splits.valid_start),
        ts(splits.test_start),
        ts(splits.test_end),
    )
    return pc.case_when(
        pc.make_struct(
            pc.and_(pc.greater_equal(stime, lo), pc.less(stime, v)),
            pc.and_(pc.greater_equal(stime, v), pc.less(stime, te)),
            pc.and_(pc.greater_equal(stime, te), pc.less(stime, hi)),
        ),
        "train",
        "valid",
        "test",
        "out_of_period",
    )


def sequence_stats(events: pa.Table) -> dict[str, Any]:
    """系列 (user, sequence) ごとの観測イベント数と sequence_length の比較（集計値のみ）."""
    """系列 (user, sequence) ごとの観測イベント数と sequence_length の比較（集計値のみ）.

    系列の期待長の区分（P05）:
      - known: 系列内の sequence_length がすべて同じ正の整数（null なし）
      - unknown: sequence_length がすべて null、または 0 以下を含む
      - inconsistent: 系列内で値が複数ある、または null と値が混在
    部分欠落系列 = known かつ 観測イベント数 < 期待長。
    欠落系列の割合（系列数ベース）と欠落イベントの割合（イベント数ベース）は別の指標として出す。
    """
    if events.num_rows == 0:
        return {
            "sequences": 0,
            "sessions": 0,
            "sequences_known_length": 0,
            "sequences_unknown_length": 0,
            "sequences_inconsistent_length": 0,
            "sequences_partial": 0,
            "sequence_partial_rate": None,
            "sequence_partial_rate_known_length": None,
            "missing_event_rate_known_length": None,
        }
    seq = events.group_by(["user_pseudo_id", "sequence_id"]).aggregate(
        [
            ([], "count_all"),
            ("sequence_length", "min"),
            ("sequence_length", "max"),
            ("sequence_length", "count"),
        ]
    )
    sessions = events.group_by(["user_pseudo_id", "session_id"]).aggregate([]).num_rows
    n = seq.num_rows
    known = partial = expected_events = missing_events = unknown = inconsistent = gt = 0
    for obs, lo, hi, cnt in zip(
        seq["count_all"].to_pylist(),
        seq["sequence_length_min"].to_pylist(),
        seq["sequence_length_max"].to_pylist(),
        seq["sequence_length_count"].to_pylist(),
        strict=True,
    ):
        if cnt == 0 or (lo is not None and lo <= 0):
            unknown += 1
        elif lo != hi or cnt != obs:
            inconsistent += 1
        else:
            known += 1
            expected_events += lo
            if obs < lo:
                partial += 1
                missing_events += lo - obs
            elif obs > lo:
                gt += 1
    return {
        "sequences": n,
        "sessions": sessions,
        "sequences_known_length": known,
        "sequences_unknown_length": unknown,
        "sequences_inconsistent_length": inconsistent,
        "sequences_null_length": _n(pc.equal(seq["sequence_length_count"], 0)),
        "sequences_partial": partial,
        "sequences_observed_gt_length": gt,
        # 分母: 全系列数
        "sequence_partial_rate": partial / n,
        # 分母: 期待系列長が既知の系列数
        "sequence_partial_rate_known_length": partial / known if known else None,
        # 分母: 期待系列長が既知の系列の期待イベント数の合計
        "missing_event_rate_known_length": missing_events / expected_events
        if expected_events
        else None,
    }


def latest_snapshot_as_of(events: pa.Table, query_time: dt.datetime) -> pa.Table:
    """クエリ時刻以前（stime <= t）で最新の商品属性スナップショットを item_id ごとに返す.

    クエリ時刻より後のイベント・属性更新は入力から除外してから集約するため混入しない。
    同時刻に複数行がある場合は属性 JSON の辞書順最小を採用する（行順に依存しない）。
    """
    t = pa.scalar(query_time.astimezone(dt.UTC), type=UTC_US)
    past = events.filter(pc.less_equal(events["stime"], t))
    if past.num_rows == 0:
        return past.select(["item_id"]).append_column("snapshot_stime", pa.array([], UTC_US))
    latest = past.group_by("item_id").aggregate([("stime", "max")])
    joined = past.join(latest, keys="item_id")
    joined = joined.filter(pc.equal(joined["stime"], pc.cast(joined["stime_max"], UTC_US)))
    rows: dict[int, dict[str, Any]] = {}

    def order(r: dict[str, Any]) -> tuple[str, str]:
        # 第 1 キー: 属性 JSON（None→""）、第 2 キー: 型付き JSON（null と空文字を区別）
        return (_attr_key(r, REC_SNAPSHOT_COLUMNS), typed_key(r, REC_SNAPSHOT_COLUMNS))

    for r in joined.select(["item_id", "stime", *REC_SNAPSHOT_COLUMNS]).to_pylist():
        cur = rows.get(r["item_id"])
        if cur is None or order(r) < order(cur):
            rows[r["item_id"]] = r
    out = pa.Table.from_pylist([rows[k] for k in sorted(rows)])
    return out.rename_columns(["snapshot_stime" if c == "stime" else c for c in out.column_names])
