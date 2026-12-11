"""ML-00: MerRec の公開メタデータと少量サンプルを確認する調査用スクリプト（標準ライブラリのみ）.

目的:
    Hugging Face のデータセットビューアー API（datasets-server）と Hub API から
    スキーマ・行数・列統計（許可リストに含まれる項目のみ）を取得し、必要に応じて
    乱数シードで選んだ重複しない行ブロック（1 ブロック最大 100 行、最大 10 ブロック、
    採用は累積最大 1,000 行）を取得して **集計値のみ** を標準出力に表示する。

安全上の制約:
    - 行データはファイルに保存しない。ID・商品名・セッション等の実値は出力しない。
    - 外部レスポンス由来の任意文字列・例外本文は出力しない（固定メッセージと分類コードのみ）。
    - アプリケーションが読み取る HTTP 本文バイト数を、1 リクエスト 5 MiB・合計 20 MiB に制限する
      （HTTP ヘッダー、TLS、OS や HTTP ライブラリの先読みを含む実通信量の保証ではない）。
    - リダイレクトは追従せずエラーにする。暗黙の再試行は行わない。
    - Parquet シャード本体はダウンロードしない。
    - ビューアー API はデータセットの revision を指定できないため、取得対象の版は固定されない。
      表示する Hub の revision は「取得時点の main の記録」であり、固定取得ではない。

実行方法（リポジトリルートで。実データ行の取得は事前承認が必要）:
    python3 ml/scripts/ml00_inspect_merrec.py --metadata-only
    python3 ml/scripts/ml00_inspect_merrec.py --blocks 5 --seed 42
    python3 ml/scripts/ml00_inspect_merrec.py --offsets 53710184,239081663

終了コード: 0 正常 / 1 取得・検証エラー（分類コードを標準エラーに表示） / 2 引数エラー
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import http.client
import json
import math
import random
import re
import socket
import statistics
import sys
import urllib.error
import urllib.request
from typing import Any, TextIO

DATASET = "mercari-us/merrec"
VIEWER_API = "https://datasets-server.huggingface.co"
HUB_API = f"https://huggingface.co/api/datasets/{DATASET}"

PER_REQUEST_CAP = 5 * 1024 * 1024
TOTAL_CAP = 20 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
MAX_LENGTH_DIGITS = 18  # Content-Length の桁数上限（巨大整数の変換を避ける）
TIMEOUT_SECONDS = 30
ROWS_PER_BLOCK = 100
MAX_BLOCKS = 10
MAX_ROWS = 1_000

ERRORS = {
    "E_HTTP": "HTTP エラー応答を受信したため中断しました（本文は読み取っていません）",
    "E_REDIRECT": "リダイレクト応答を受信したため中断しました（追従しません）",
    "E_TIMEOUT": "タイムアウトしたため中断しました（再試行しません）",
    "E_NETWORK": "通信エラーのため中断しました（再試行しません）",
    "E_BUDGET": "HTTP 本文の読み取り上限に達する、または超えるため中断しました",
    "E_LENGTH": "本文長の情報（Content-Length / Transfer-Encoding）が不正・矛盾している、"
    "または本文が不完全なため中断しました",
    "E_JSON": "JSON として解析できない応答のため中断しました",
    "E_SCHEMA": "応答の構造が想定と異なるため中断しました",
    "E_ROWS": "要求行数を超える行を含む応答のため中断しました",
    "E_SMALL": "データセットの行数が要求ブロック数に対して不足しています",
    "E_INTERNAL": "内部エラーのため中断しました",
}

# 想定スキーマ（出力する列名は外部応答ではなくこの定数から取る）。
EXPECTED_SCHEMA = {
    "user_id": "int64",
    "stime": "timestamp[us]",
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
REQUIRED_NON_NULL = {
    "user_id",
    "stime",
    "session_id",
    "sequence_id",
    "event_id",
    "item_id",
    "product_id",
    "name",
    "price",
}

# 文字列の頻度を出力してよい列と、その既知の安全な値（それ以外は "<other>" に集約）。
SAFE_LABELS = {
    "event_id": {
        "item_view",
        "item_like",
        "item_add_to_cart_tap",
        "offer_make",
        "buy_start",
        "buy_comp",
    },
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
# 統計値を出力してよい列と項目（ID 列・自由記述列は欠損数・欠損率のみ）。
NULL_ONLY = ("nan_count", "nan_proportion")
NUMERIC_STATS = NULL_ONLY + ("min", "median", "max", "mean")
STAT_ALLOWLIST = {col: NULL_ONLY for col in EXPECTED_SCHEMA}
EXPECTED_COLUMN_NAMES = {c: c for c in EXPECTED_SCHEMA}  # 出力用の列名は定数から取る
STAT_ALLOWLIST.update({"price": NUMERIC_STATS, "sequence_length": NUMERIC_STATS})
STIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ]\d{2}:\d{2}:\d{2}(\.\d+)?$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ITEM_ATTRS = (
    "name",
    "price",
    "c2_id",
    "brand_id",
    "item_condition_id",
    "size_id",
    "color",
    "shipper_id",
)


class InspectError(Exception):
    """安全な分類コードのみを持つ例外（外部由来の文字列を保持しない）."""

    def __init__(self, code: str, status: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # 追従しない → urllib が HTTPError（3xx）を送出する


def build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(NoRedirectHandler)


class ByteBudget:
    """アプリケーションが読み取る HTTP 本文バイト数の予算."""

    def __init__(self, total_cap: int = TOTAL_CAP, per_request_cap: int = PER_REQUEST_CAP) -> None:
        self.total_cap = total_cap
        self.per_request_cap = per_request_cap
        self.used = 0

    def fetch(self, opener: Any, url: str) -> bytes:
        allowed = min(self.per_request_cap, self.total_cap - self.used)
        if allowed <= 0:
            raise InspectError("E_BUDGET")
        req = urllib.request.Request(url, headers={"Accept-Encoding": "identity"})
        try:
            resp = opener.open(req, timeout=TIMEOUT_SECONDS)
        except urllib.error.HTTPError as e:
            status = e.code if isinstance(e.code, int) else None
            e.close()  # エラー本文は読み取らない
            if status is not None and 300 <= status < 400:
                raise InspectError("E_REDIRECT", status) from None
            raise InspectError("E_HTTP", status) from None
        except (TimeoutError, socket.timeout):
            raise InspectError("E_TIMEOUT") from None
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)):
                raise InspectError("E_TIMEOUT") from None
            raise InspectError("E_NETWORK") from None
        except OSError:
            raise InspectError("E_NETWORK") from None
        with resp:
            return self._read_body(resp, allowed)

    def _read_body(self, resp: Any, allowed: int) -> bytes:
        status = getattr(resp, "status", None)
        if status != 200:
            raise InspectError("E_REDIRECT" if status and 300 <= status < 400 else "E_HTTP", status)
        expected = parse_body_framing(resp.headers)
        # 独自判定（Transfer-Encoding の有無）と、実際に本文を読む HTTP パーサーの状態が
        # 一致しない応答は、本文を読む前に拒否する（状態が確認できない場合も拒否）。
        parser_chunked = getattr(resp, "chunked", None)
        if not isinstance(parser_chunked, bool) or parser_chunked != (
            resp.headers.get("Transfer-Encoding") is not None
        ):
            raise InspectError("E_LENGTH")
        if expected is not None and expected > allowed:
            raise InspectError("E_BUDGET")  # 本文を読む前に拒否
        limit = expected if expected is not None else allowed
        chunks: list[bytes] = []
        got = 0
        try:
            while got < limit:
                chunk = resp.read(min(CHUNK_SIZE, limit - got))
                if not chunk:
                    break
                got += len(chunk)
                self.used += len(chunk)  # 読み取った時点で必ず集計する
                chunks.append(chunk)
        except http.client.IncompleteRead as e:
            # 今回の read 呼び出しでライブラリがアプリに渡した部分本文のみを加算する
            # （前のチャンクは返却時に加算済みのため二重計上しない）。内容は使わない。
            partial = e.partial if isinstance(e.partial, (bytes, bytearray)) else b""
            self.used += len(partial)
            raise InspectError("E_LENGTH") from None
        except http.client.HTTPException:
            raise InspectError("E_LENGTH") from None  # チャンク行の異常等
        except (TimeoutError, socket.timeout):
            raise InspectError("E_TIMEOUT") from None
        except OSError:
            raise InspectError("E_NETWORK") from None
        if expected is not None and got != expected:
            raise InspectError("E_LENGTH")  # 本文が Content-Length より短い
        if expected is None and got >= allowed:
            # 追加の 1 バイトを読まずに完結を確認できないため、安全側で中断する
            raise InspectError("E_BUDGET")
        return b"".join(chunks)

    def get_json(self, opener: Any, url: str) -> Any:
        body = self.fetch(opener, url)
        try:
            return json.loads(body, parse_constant=_reject_constant)
        except ValueError:  # JSONDecodeError / UnicodeDecodeError
            raise InspectError("E_JSON") from None


def _reject_constant(_name: str) -> Any:
    # NaN / Infinity / -Infinity は非標準 JSON のため拒否する
    raise InspectError("E_SCHEMA")


def parse_body_framing(headers: Any) -> int | None:
    """本文長の宣言を保守的に検証し、Content-Length（なければ None）を返す.

    規則:
      - Transfer-Encoding と Content-Length の併存は拒否する。
      - Transfer-Encoding は単一ヘッダーで、値が http.client.HTTPResponse.begin() と同じ判定
        （`value.lower() == "chunked"`。前後の空白・タブは除去しない）で chunked となる場合のみ
        許容し、それ以外（"chunked " や "chunked\t"、gzip、"gzip, chunked"、複数ヘッダー等）
        は拒否する。
      - Content-Length は全ヘッダー値をカンマで分割し、各要素が 1〜18 桁の ASCII 数字で、
        すべて同じ値の場合のみ受理する（同一値の重複・"2, 2" は受理、"2, 9" や空要素は拒否）。
    """
    lengths = headers.get_all("Content-Length") or []
    encodings = headers.get_all("Transfer-Encoding") or []
    if encodings:
        if lengths:
            raise InspectError("E_LENGTH")
        if len(encodings) != 1 or str(encodings[0]).lower() != "chunked":
            raise InspectError("E_LENGTH")
        return None
    if not lengths:
        return None
    values = set()
    for raw in lengths:
        for part in str(raw).split(","):
            text = part.strip()
            if not (text.isascii() and text.isdigit() and len(text) <= MAX_LENGTH_DIGITS):
                raise InspectError("E_LENGTH")
            values.add(int(text))
    if len(values) != 1:
        raise InspectError("E_LENGTH")  # 矛盾する Content-Length
    return values.pop()


# ---------------------------------------------------------------- 引数


def blocks_arg(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("整数を指定してください") from None
    if not 1 <= n <= MAX_BLOCKS:
        raise argparse.ArgumentTypeError(f"1〜{MAX_BLOCKS} の範囲で指定してください")
    return n


def offsets_arg(value: str) -> list[int]:
    try:
        offsets = [int(x) for x in value.split(",")]
    except ValueError:
        raise argparse.ArgumentTypeError("カンマ区切りの整数を指定してください") from None
    if not 1 <= len(offsets) <= MAX_BLOCKS or any(o < 0 for o in offsets):
        raise argparse.ArgumentTypeError(f"0 以上の整数を 1〜{MAX_BLOCKS} 個指定してください")
    return sorted(offsets)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MerRec の公開メタデータと少量サンプルの集計")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--metadata-only", action="store_true", help="行データを取得しない")
    mode.add_argument("--blocks", type=blocks_arg, help=f"取得ブロック数 1〜{MAX_BLOCKS}（既定 5）")
    mode.add_argument("--offsets", type=offsets_arg, help="明示的な開始オフセット（再現用）")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(argv)
    if not args.metadata_only and args.offsets is None and args.blocks is None:
        args.blocks = 5
    return args


# ---------------------------------------------------------------- オフセット


def block_length(n_rows: int) -> int:
    return min(ROWS_PER_BLOCK, n_rows)


def choose_offsets(n_rows: int, blocks: int, seed: int) -> list[int]:
    """重複しない blocks 個のブロック開始位置を一様に選ぶ（最終オフセット n_rows-L を含む）."""
    if n_rows <= 0:
        raise InspectError("E_SMALL")
    length = block_length(n_rows)
    free = n_rows - blocks * length
    if free < 0:
        raise InspectError("E_SMALL")
    rng = random.Random(seed)
    picks = sorted(rng.sample(range(free + blocks), blocks))
    return [p - i + i * length for i, p in enumerate(picks)]


def validate_offsets(n_rows: int, offsets: list[int]) -> None:
    length = block_length(n_rows)
    if n_rows <= 0 or any(o > n_rows - length for o in offsets):
        raise InspectError("E_SMALL")
    if any(b - a < length for a, b in zip(offsets, offsets[1:], strict=False)):
        raise InspectError("E_SMALL")  # ブロックが重複する


# ---------------------------------------------------------------- 応答の検証


def is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def is_num(v: Any) -> bool:
    """bool を除く有限の数値のみ True（NaN・±Infinity・float に変換できない巨大整数は False）."""
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def validate_row(row: Any) -> dict:
    if not isinstance(row, dict):
        raise InspectError("E_SCHEMA")
    for col, dtype in EXPECTED_SCHEMA.items():
        if col not in row:
            raise InspectError("E_SCHEMA")
        v = row[col]
        if v is None:
            if col in REQUIRED_NON_NULL:
                raise InspectError("E_SCHEMA")
            continue
        if dtype == "int64":
            ok = is_int(v)
        elif dtype == "float64":
            ok = is_num(v)
        else:
            ok = isinstance(v, str)
        if not ok:
            raise InspectError("E_SCHEMA")
    return row


def extract_rows(payload: Any, requested: int) -> list[dict]:
    if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
        raise InspectError("E_SCHEMA")
    entries = payload["rows"]
    if len(entries) > requested:
        raise InspectError("E_ROWS")
    rows = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise InspectError("E_SCHEMA")
        rows.append(validate_row(entry.get("row")))
    return rows


# ---------------------------------------------------------------- 集計


def quantile_nearest_rank(sorted_values: list[float], q: float) -> float:
    """最近順位法: 小さい方から ceil(q*n) 番目（1 始まり、最小 1 番目）の値."""
    n = len(sorted_values)
    rank = max(1, math.ceil(round(q * n, 9)))
    return sorted_values[min(rank, n) - 1]


def safe_counter(values: list[Any], column: str) -> dict[str, int]:
    allowed = SAFE_LABELS[column]
    out: collections.Counter[str] = collections.Counter()
    for v in values:
        out[v if isinstance(v, str) and v in allowed else "<other>"] += 1
    return dict(sorted(out.items()))


def summarize_rows(rows: list[dict]) -> dict[str, Any]:
    """行の集計値のみを返す（ID・商品名などの実値は含めない）."""
    items: dict[int, list[dict]] = collections.defaultdict(list)
    for r in rows:
        items[r["item_id"]].append(r)
    seq_users: dict[str, set[int]] = collections.defaultdict(set)
    for r in rows:
        seq_users[r["sequence_id"]].add(r["user_id"])
    # product_id は必須（null は validate_row で拒否）。空文字列はグループに含めず件数のみ数える。
    products: dict[str, list[dict]] = collections.defaultdict(list)
    empty_product_rows = 0
    for r in rows:
        if r["product_id"].strip():
            products[r["product_id"]].append(r)
        else:
            empty_product_rows += 1
    multi_items = [v for v in items.values() if len(v) > 1]
    multi_products = [v for v in products.values() if len({x["item_id"] for x in v}) > 1]

    buy_same = buy_diff = 0
    for v in items.values():
        buy = {x["price"] for x in v if x["event_id"] in ("buy_start", "buy_comp")}
        if {x["event_id"] for x in v} >= {"buy_start", "buy_comp"}:
            if len(buy) == 1:
                buy_same += 1
            else:
                buy_diff += 1

    prices = sorted(float(r["price"]) for r in rows)
    dates = sorted(m.group(1) for r in rows if (m := STIME_RE.match(r["stime"])))
    return {
        "rows_adopted": len(rows),
        "unique_items": len(items),
        "unique_users": len({r["user_id"] for r in rows}),
        "unique_sessions_user_session": len({(r["user_id"], r["session_id"]) for r in rows}),
        "unique_session_id_values": len({r["session_id"] for r in rows}),
        "unique_sequences_user_seq": len({(r["user_id"], r["sequence_id"]) for r in rows}),
        "unique_sequence_ids": len(seq_users),
        "sequence_ids_shared_by_multiple_users": sum(len(u) > 1 for u in seq_users.values()),
        "event_id": safe_counter([r["event_id"] for r in rows], "event_id"),
        "item_condition_name": safe_counter(
            [r["item_condition_name"] for r in rows], "item_condition_name"
        ),
        "shipper_name": safe_counter([r["shipper_name"] for r in rows], "shipper_name"),
        "c0_name": safe_counter([r["c0_name"] for r in rows], "c0_name"),
        "null_counts": {
            c: sum(r[c] is None for r in rows)
            for c in ("brand_name", "brand_id", "c2_name", "size_name", "color")
        },
        "brand_name_null_and_brand_id_0": sum(
            r["brand_name"] is None and r["brand_id"] == 0 for r in rows
        ),
        "brand_name_null_and_brand_id_not_0": sum(
            r["brand_name"] is None and r["brand_id"] != 0 for r in rows
        ),
        "items_with_multiple_rows": len(multi_items),
        "items_attr_changed": {
            a: sum(len({x[a] for x in v}) > 1 for v in multi_items) for a in ITEM_ATTRS
        },
        "items_with_buy_start_and_buy_comp": buy_same + buy_diff,
        "items_buy_price_same": buy_same,
        "items_buy_price_different": buy_diff,
        "product_ids": len(products),
        "product_id_empty_rows": empty_product_rows,
        "product_id_max_unique_items": max(
            (len({x["item_id"] for x in v}) for v in products.values()), default=None
        ),
        "product_ids_with_multiple_items": len(multi_products),
        "multi_item_product_ids_name_varies": sum(
            len({x["name"] for x in v}) > 1 for v in multi_products
        ),
        "multi_item_product_ids_condition_varies": sum(
            len({x["item_condition_id"] for x in v}) > 1 for v in multi_products
        ),
        "price_median": statistics.median(prices) if prices else None,
        "price_quantiles_nearest_rank": {
            q: quantile_nearest_rank(prices, q) for q in (0.1, 0.25, 0.75, 0.9, 0.99)
        }
        if prices
        else {},
        "price_min": prices[0] if prices else None,
        "price_max": prices[-1] if prices else None,
        "stime_date_min": dates[0] if dates else None,
        "stime_date_max": dates[-1] if dates else None,
        "stime_unparsed": len(rows) - len(dates),
        "ascii_only_names": sum(r["name"].isascii() for r in rows),
    }


def summarize_statistics(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or not isinstance(payload.get("statistics"), list):
        raise InspectError("E_SCHEMA")
    out: dict[str, Any] = {
        "num_examples": payload.get("num_examples")
        if is_int(payload.get("num_examples"))
        else None,
        "partial": payload.get("partial") if isinstance(payload.get("partial"), bool) else None,
        "columns": {},
        "unexpected_columns": 0,
    }
    for entry in payload["statistics"]:
        name = entry.get("column_name") if isinstance(entry, dict) else None
        if name not in STAT_ALLOWLIST:
            out["unexpected_columns"] += 1
            continue
        stats = entry.get("column_statistics")
        stats = stats if isinstance(stats, dict) else {}
        col = {k: stats[k] for k in STAT_ALLOWLIST[name] if is_num(stats.get(k))}
        freqs = stats.get("frequencies")
        if name in SAFE_LABELS and isinstance(freqs, dict):
            safe: collections.Counter[str] = collections.Counter()
            for label, count in freqs.items():
                if is_int(count):
                    safe[label if label in SAFE_LABELS[name] else "<other>"] += count
            col["frequencies"] = dict(sorted(safe.items()))
        out["columns"][EXPECTED_COLUMN_NAMES[name]] = col
    return out


def summarize_info(payload: Any) -> dict[str, Any]:
    try:
        info = payload["dataset_info"]["default"]
        n_rows = info["splits"]["train"]["num_examples"]
        features = info["features"]
    except (KeyError, TypeError):
        raise InspectError("E_SCHEMA") from None
    if not is_int(n_rows) or n_rows < 0 or not isinstance(features, dict):
        raise InspectError("E_SCHEMA")
    dtypes = {k: v.get("dtype") if isinstance(v, dict) else None for k, v in features.items()}
    return {
        "num_rows": n_rows,
        "download_size": info.get("download_size") if is_int(info.get("download_size")) else None,
        "expected_columns_present": sum(c in dtypes for c in EXPECTED_SCHEMA),
        "expected_columns_total": len(EXPECTED_SCHEMA),
        "dtype_mismatch": [c for c, t in EXPECTED_SCHEMA.items() if c in dtypes and dtypes[c] != t],
        "missing_columns": [c for c in EXPECTED_SCHEMA if c not in dtypes],
        "unexpected_columns": sum(k not in EXPECTED_SCHEMA for k in dtypes),
    }


def summarize_hub(payload: Any) -> dict[str, Any]:
    sha = payload.get("sha") if isinstance(payload, dict) else None
    gated = payload.get("gated") if isinstance(payload, dict) else None
    return {
        "hub_main_sha_at_fetch": sha if isinstance(sha, str) and SHA_RE.match(sha) else None,
        "gated": gated if isinstance(gated, bool) else None,
    }


# ---------------------------------------------------------------- 実行


def emit(out: TextIO, key: str, value: Any) -> None:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    out.write(f"{key}: {text}\n")


def run(args: argparse.Namespace, opener: Any, out: TextIO, budget: ByteBudget) -> None:
    emit(out, "fetched_at_utc", dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    emit(out, "viewer_api_revision", "not pinned (viewer API serves its processed version)")
    emit(out, "hub", summarize_hub(budget.get_json(opener, HUB_API)))
    info = summarize_info(budget.get_json(opener, f"{VIEWER_API}/info?dataset={DATASET}"))
    emit(out, "info", info)
    stats_url = f"{VIEWER_API}/statistics?dataset={DATASET}&config=default&split=train"
    emit(out, "statistics", summarize_statistics(budget.get_json(opener, stats_url)))
    if args.metadata_only:
        return

    n_rows = info["num_rows"]
    if args.offsets is not None:
        offsets = args.offsets
        validate_offsets(n_rows, offsets)
    else:
        offsets = choose_offsets(n_rows, args.blocks, args.seed)
    emit(out, "offsets", offsets)
    emit(out, "row_order_note", "viewer row order vs. parquet file order is not verified")

    length = block_length(n_rows)
    rows: list[dict] = []
    requested = received = 0
    try:
        for off in offsets:
            take = min(length, MAX_ROWS - len(rows))
            if take <= 0:
                break
            url = (
                f"{VIEWER_API}/rows?dataset={DATASET}&config=default&split=train"
                f"&offset={off}&length={take}"
            )
            requested += take
            payload = budget.get_json(opener, url)
            block = extract_rows(payload, take)
            received += len(block)
            rows.extend(block[: MAX_ROWS - len(rows)])
    finally:
        emit(out, "rows_requested", requested)
        emit(out, "rows_received_valid", received)
        emit(out, "rows_adopted", len(rows))
        if rows:
            emit(out, "summary", summarize_rows(rows))


def main(
    argv: list[str] | None = None,
    opener: Any = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    args = parse_args(argv)  # 引数エラーは argparse が終了コード 2 で終了する
    budget = ByteBudget()
    code = 0
    try:
        run(args, opener or build_opener(), out, budget)
    except InspectError as e:
        status = f" status={e.status}" if is_int(e.status) else ""
        err.write(f"error: {e.code}{status}: {ERRORS.get(e.code, ERRORS['E_INTERNAL'])}\n")
        code = 1
    except Exception:  # 外部由来の例外本文を出力しない
        err.write(f"error: E_INTERNAL: {ERRORS['E_INTERNAL']}\n")
        code = 1
    emit(out, "http_body_bytes_read", budget.used)
    return code


if __name__ == "__main__":
    sys.exit(main())
