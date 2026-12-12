"""Hub メタデータの取得、対象シャードの選定、取得 manifest、承認ゲート.

メタデータ取得（ファイル一覧・サイズ・LFS の SHA-256）は Hugging Face Hub の公式メタデータ API
（revision 情報と、対象月ディレクトリの tree）のみを使い、商品行・Parquet 本文には一切アクセス
しない。取得先 URL はページネーション先を含めて、対象の repo・repo_type・revision・月ディレクトリの
API パスに完全一致し、許可したクエリパラメーターだけを持つものに限定する（通信前に検証）。
HTTP リダイレクトは追従せず、リダイレクト応答の本文も読まない。

応答本文は 1 リクエストあたり上限付き、かつ manifest 生成全体の累積上限付きで読む。上流の本文・
例外メッセージは出力しない（固定の分類コードのみ）。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import json
import random
import re
import socket
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import fsutil
from .config import FULL_SHA_RE, PipelineConfig
from .http_safety import (
    LENGTH,
    HttpSafetyError,
    check_response_framing,
    validate_https_url,
)

HUB = "https://huggingface.co"
HUB_HOST = "huggingface.co"
MANIFEST_VERSION = 1
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
OID_RE = re.compile(r"^[0-9a-f]{40}$")
SHARD_NAME_RE = re.compile(r"^[0-9]{12}\.parquet$")
MAX_PAGES = 5  # 1 か月の tree のページ数上限
METADATA_READ_CHUNK = 65_536
# manifest 生成 1 回あたりの累積本文上限（1 リクエストの上限 metadata_max_bytes とは別）
METADATA_TOTAL_MAX_BYTES = 20_000_000
# ページネーション先で許可するクエリパラメーター（cursor は次ページに必須）
PAGE_QUERY_KEYS = frozenset({"cursor", "expand", "limit"})
CURSOR_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{1,1024}$")
SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
SELECTION_METHOD = (
    "per month: keep entries '<month>/<12 digits>.parquet', sort paths, "
    "random.Random(f'merrec-shards:{seed}:{month}').sample(paths, k), sort selection"
)

APPROVED = "approved"
LICENSE_CONFIRMED = "confirmed_by_project_management"

METADATA_ERRORS = {
    "E_HTTP": "HTTP エラー応答（本文は読んでいません）",
    "E_REDIRECT": "リダイレクト応答（追従せず、本文も読んでいません）",
    "E_TIMEOUT": "タイムアウト（再試行しません）",
    "E_NETWORK": "通信エラー（再試行しません）",
    "E_PROTOCOL": "HTTP 応答を解析できません（内容は出力しません）",
    "E_URL": "メタデータ取得先 URL が許可された API パスではありません（通信していません）",
    "E_TOO_LARGE": "応答本文が上限を超えました",
    "E_BUDGET": "メタデータ取得の累積本文量・リクエスト数が上限を超えました",
    "E_LENGTH": "本文長の宣言（Content-Length / Transfer-Encoding）が不正・矛盾、"
    "または本文が不完全",
    "E_ENCODING": "想定外の Content-Encoding です",
    "E_JSON": "JSON として解析できません",
    "E_SCHEMA": "応答の構造が想定と異なります",
    "E_REVISION": "revision が設定値と一致しません",
    "E_PAGINATION": "ページ数が上限を超えたか、ページ URL が不正・循環しています",
    "E_SHORTAGE": "月別のシャード数が不足しています",
}


class MetadataError(Exception):
    def __init__(self, code: str, status: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


class ManifestError(Exception):
    """manifest の不整合（固定コードのみ）."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------- メタデータ取得


class _RejectRedirect(urllib.request.HTTPRedirectHandler):
    """リダイレクトを追従しない。標準ハンドラーと異なり、応答本文を読まずに閉じる."""

    def _reject(self, req, fp, code, msg, headers):
        try:
            if fp is not None:
                fp.close()
        finally:
            raise MetadataError("E_REDIRECT", code if isinstance(code, int) else None)

    http_error_301 = http_error_302 = http_error_303 = _reject
    http_error_307 = http_error_308 = _reject

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MetadataError("E_REDIRECT", code if isinstance(code, int) else None)


def metadata_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_RejectRedirect)


class MetadataBudget:
    """manifest 生成 1 回分の累積本文量・リクエスト数の上限（アプリが受け取った本文バイト数）."""

    def __init__(self, max_bytes: int = METADATA_TOTAL_MAX_BYTES, max_requests: int = 64) -> None:
        self.max_bytes = max_bytes
        self.max_requests = max_requests
        self.used = 0
        self.requests = 0

    def start_request(self, per_request_cap: int) -> int:
        self.requests += 1
        if self.requests > self.max_requests:
            raise MetadataError("E_BUDGET")
        allowed = min(per_request_cap, self.max_bytes - self.used)
        if allowed <= 0:
            raise MetadataError("E_BUDGET")
        return allowed


def fetch_json(
    opener: Any,
    url: str,
    max_bytes: int,
    timeout: float,
    budget: MetadataBudget | None = None,
) -> tuple[Any, Any]:
    """上限付きで JSON を取得し (payload, headers) を返す（https://huggingface.co のみ）."""
    try:
        validate_https_url(url, (HUB_HOST,))
    except HttpSafetyError:
        raise MetadataError("E_URL") from None
    budget = budget or MetadataBudget(max_bytes=max_bytes, max_requests=1)
    allowed = budget.start_request(max_bytes)
    req = urllib.request.Request(
        url, headers={"Accept-Encoding": "identity", "Accept": "application/json"}
    )
    try:
        resp = opener.open(req, timeout=timeout)
    except MetadataError:
        raise
    except urllib.error.HTTPError as e:
        status = e.code if isinstance(e.code, int) else None
        e.close()  # エラー本文は読まない
        code = "E_REDIRECT" if status is not None and 300 <= status < 400 else "E_HTTP"
        raise MetadataError(code, status) from None
    except (TimeoutError, socket.timeout):
        raise MetadataError("E_TIMEOUT") from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, (TimeoutError, socket.timeout)):
            raise MetadataError("E_TIMEOUT") from None
        raise MetadataError("E_NETWORK") from None
    except OSError:  # RemoteDisconnected（ConnectionResetError でもある）を含む
        raise MetadataError("E_NETWORK") from None
    except http.client.HTTPException:  # BadStatusLine 等（応答行の内容は出力しない）
        raise MetadataError("E_PROTOCOL") from None
    except ValueError:
        raise MetadataError("E_PROTOCOL") from None
    with resp:
        body = _read_metadata_body(resp, max_bytes, allowed, budget)
        try:
            return json.loads(body, parse_constant=_reject), resp.headers
        except ValueError:  # JSONDecodeError / UnicodeDecodeError
            raise MetadataError("E_JSON") from None


def _read_metadata_body(resp: Any, max_bytes: int, allowed: int, budget: MetadataBudget) -> bytes:
    status = getattr(resp, "status", None)
    if status != 200:
        code = "E_REDIRECT" if isinstance(status, int) and 300 <= status < 400 else "E_HTTP"
        raise MetadataError(code, status if isinstance(status, int) else None)
    try:
        mode, length = check_response_framing(resp)
    except HttpSafetyError as e:
        raise MetadataError("E_ENCODING" if e.code == "H_ENCODING" else "E_LENGTH") from None
    if mode == LENGTH and length is not None:
        if length > max_bytes:
            raise MetadataError("E_TOO_LARGE")  # 本文を読む前に拒否
        if length > allowed:
            raise MetadataError("E_BUDGET")
    limit = length if mode == LENGTH and length is not None else allowed
    chunks: list[bytes] = []
    got = 0
    try:
        while got < limit:
            n = min(METADATA_READ_CHUNK, limit - got)
            chunk = resp.read(n)
            if not isinstance(chunk, (bytes, bytearray)):
                raise MetadataError("E_PROTOCOL")
            if len(chunk) > n:
                budget.used += len(chunk)
                raise MetadataError("E_TOO_LARGE")
            if not chunk:
                break
            got += len(chunk)
            budget.used += len(chunk)  # 受け取った時点で必ず計上する
            chunks.append(bytes(chunk))
    except MetadataError:
        raise
    except http.client.IncompleteRead as e:
        # この read 呼び出しでアプリに渡された部分本文のみを加算する（前のチャンクは計上済み）
        partial = e.partial if isinstance(e.partial, (bytes, bytearray)) else b""
        budget.used += len(partial)
        raise MetadataError("E_LENGTH") from None
    except http.client.HTTPException:
        raise MetadataError("E_PROTOCOL") from None
    except (TimeoutError, socket.timeout):
        raise MetadataError("E_TIMEOUT") from None
    except OSError:
        raise MetadataError("E_NETWORK") from None
    except ValueError:  # チャンクサイズ行の異常（http.client が ValueError を送出する）
        raise MetadataError("E_PROTOCOL") from None
    if mode == LENGTH:
        if got != length:
            raise MetadataError("E_LENGTH")  # Content-Length より短い
    elif got >= allowed:
        # chunked で上限に達した: 追加の 1 バイトを読まずに終端を確認できないため拒否する
        raise MetadataError("E_TOO_LARGE" if allowed >= max_bytes else "E_BUDGET")
    return b"".join(chunks)


def _reject(_name: str) -> Any:
    raise MetadataError("E_JSON")


_LINK_RE = re.compile(r"^\s*<([^<>]*)>\s*(?:;(.*))?$")


def _next_link(headers: Any, base_url: str = HUB + "/") -> str | None:
    """Link ヘッダーから rel="next" の URL を取り出す（相対 URL は base_url 基準で解決する）.

    ここではスキーム・ホスト等の URL 単体の検証のみ行い、API パス・クエリの検証は
    validate_page_url で行う。rel="next" が複数ある・形式が不正な場合は拒否する。
    """
    if headers is None:
        return None
    getter = getattr(headers, "get_all", None)
    values = (getter("Link") or []) if getter else [headers.get("Link")]
    found: list[str] = []
    for value in values:
        if not value:
            continue
        for part in str(value).split(","):
            if not part.strip():
                continue
            m = _LINK_RE.match(part)
            if not m:
                raise MetadataError("E_PAGINATION")
            params = m.group(2) or ""
            rels: list[str] = []
            for p in params.split(";"):
                key, _, val = p.partition("=")
                if key.strip().lower() == "rel":
                    rels.extend(val.strip().strip('"').lower().split())
            if "next" in rels:
                found.append(m.group(1))
    if not found:
        return None
    if len(found) != 1:
        raise MetadataError("E_PAGINATION")
    url = urllib.parse.urljoin(base_url, found[0])
    try:
        validate_https_url(url, (HUB_HOST,))
    except HttpSafetyError:
        raise MetadataError("E_PAGINATION") from None
    return url


def _api_base(cfg: PipelineConfig) -> str:
    if cfg.repo_type not in ("dataset", "model", "space") or not SAFE_REPO_RE.match(cfg.repo_id):
        raise MetadataError("E_URL")
    return f"/api/{cfg.repo_type}s/{cfg.repo_id}"


def revision_path(cfg: PipelineConfig) -> str:
    return f"{_api_base(cfg)}/revision/{cfg.revision}"


def tree_path(cfg: PipelineConfig, month: str) -> str:
    if month not in cfg.months:
        raise MetadataError("E_URL")
    return f"{_api_base(cfg)}/tree/{cfg.revision}/{month}"


def validate_page_url(cfg: PipelineConfig, month: str, url: str, first: bool) -> str:
    """tree の取得先 URL を通信前に検証する（ページネーション先も同じ API パスに限定）.

    - https://huggingface.co（既定ポート、URL 内認証情報・フラグメントなし）のみ。
    - パスは対象 repo・repo_type・revision・月の tree API に**文字列として完全一致**（パーセント
      エンコード・末尾スラッシュ・大文字小文字の違いも不一致として拒否）。resolve URL や
      Dataset Viewer の行取得 API 等には遷移できない。
    - 最初のページはクエリなし。次ページは cursor（必須）・expand・limit のみ、各 1 回まで。
    """
    try:
        parts = validate_https_url(url, (HUB_HOST,))
    except HttpSafetyError:
        raise MetadataError("E_PAGINATION") from None
    if parts.hostname != HUB_HOST or parts.path != tree_path(cfg, month):
        raise MetadataError("E_PAGINATION")
    if first:
        if parts.query:
            raise MetadataError("E_PAGINATION")
        return url
    try:
        pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise MetadataError("E_PAGINATION") from None
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)) or not set(keys) <= PAGE_QUERY_KEYS or "cursor" not in keys:
        raise MetadataError("E_PAGINATION")
    values = dict(pairs)
    if not CURSOR_RE.match(values["cursor"]):
        raise MetadataError("E_PAGINATION")
    if "expand" in values and values["expand"] not in ("true", "false"):
        raise MetadataError("E_PAGINATION")
    if "limit" in values and not (
        values["limit"].isascii() and values["limit"].isdigit() and len(values["limit"]) <= 4
    ):
        raise MetadataError("E_PAGINATION")
    return url


def fetch_revision_info(
    cfg: PipelineConfig, opener: Any, budget: MetadataBudget | None = None
) -> dict[str, Any]:
    url = HUB + revision_path(cfg)
    payload, _ = fetch_json(opener, url, cfg.metadata_max_bytes, cfg.timeout_seconds, budget)
    if not isinstance(payload, dict):
        raise MetadataError("E_SCHEMA")
    sha = payload.get("sha")
    if not isinstance(sha, str) or not FULL_SHA_RE.match(sha):
        raise MetadataError("E_SCHEMA")
    if sha != cfg.revision:
        raise MetadataError("E_REVISION")
    card = payload.get("cardData")
    license_tag = card.get("license") if isinstance(card, dict) else None
    gated = payload.get("gated")
    last_modified = payload.get("lastModified")
    return {
        "sha": sha,
        "license": license_tag if isinstance(license_tag, str) else None,
        "gated": gated if isinstance(gated, bool) else None,
        "last_modified": last_modified if isinstance(last_modified, str) else None,
    }


def fetch_month_tree(
    cfg: PipelineConfig, month: str, opener: Any, budget: MetadataBudget | None = None
) -> list[dict[str, Any]]:
    budget = budget or MetadataBudget(max_requests=MAX_PAGES)
    url: str | None = validate_page_url(cfg, month, HUB + tree_path(cfg, month), first=True)
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    pages = 0
    while url is not None:
        pages += 1
        if pages > MAX_PAGES or url in seen:
            raise MetadataError("E_PAGINATION")  # 上限超過・循環
        seen.add(url)
        payload, headers = fetch_json(
            opener, url, cfg.metadata_max_bytes, cfg.timeout_seconds, budget
        )
        if not isinstance(payload, list):
            raise MetadataError("E_SCHEMA")
        entries.extend(payload)
        nxt = _next_link(headers, url)
        url = None if nxt is None else validate_page_url(cfg, month, nxt, first=False)
    return entries


# ---------------------------------------------------------------- 選定


def parse_month_entries(month: str, entries: list[Any]) -> tuple[list[dict[str, Any]], int]:
    """月ディレクトリの一覧から、その月のシャードのみを検証して返す（その他は件数のみ）."""
    shards: list[dict[str, Any]] = []
    ignored = 0
    seen: set[str] = set()
    for e in entries:
        if not isinstance(e, dict):
            raise MetadataError("E_SCHEMA")
        path = e.get("path")
        if (
            e.get("type") != "file"
            or not isinstance(path, str)
            or path.count("/") != 1
            or path.split("/")[0] != month
            or not SHARD_NAME_RE.match(path.split("/")[1])
        ):
            ignored += 1
            continue
        size, lfs = e.get("size"), e.get("lfs")
        if not isinstance(lfs, dict):
            raise MetadataError("E_SCHEMA")
        sha256, lfs_size, oid = lfs.get("oid"), lfs.get("size"), e.get("oid")
        if (
            not _is_pos_int(size)
            or size != lfs_size
            or not isinstance(sha256, str)
            or not SHA256_RE.match(sha256)
            or not isinstance(oid, str)
            or not OID_RE.match(oid)
            or path in seen
        ):
            raise MetadataError("E_SCHEMA")
        seen.add(path)
        shards.append({"path": path, "size": size, "lfs_sha256": sha256, "git_oid": oid})
    return sorted(shards, key=lambda s: s["path"]), ignored


def _is_pos_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def select_shards(shards: list[dict[str, Any]], month: str, k: int, seed: int) -> list[dict]:
    ordered = sorted(shards, key=lambda s: s["path"])
    if len(ordered) < k:
        raise MetadataError("E_SHORTAGE")
    rng = random.Random(f"merrec-shards:{seed}:{month}")
    return sorted(rng.sample(ordered, k), key=lambda s: s["path"])


def build_manifest(
    cfg: PipelineConfig,
    revision_info: dict[str, Any],
    month_entries: dict[str, list[Any]],
    fetched_at: dt.datetime,
) -> dict[str, Any]:
    months: dict[str, Any] = {}
    files: list[dict[str, Any]] = []
    for month in cfg.months:
        shards, ignored = parse_month_entries(month, month_entries.get(month, []))
        selected = select_shards(shards, month, cfg.shards_per_month, cfg.selection_seed)
        months[month] = {
            "available_shards": len(shards),
            "available_bytes": sum(s["size"] for s in shards),
            "ignored_entries": ignored,
            "selected_shards": len(selected),
            "selected_bytes": sum(s["size"] for s in selected),
        }
        files.extend({**s, "month": month} for s in selected)
    total = sum(f["size"] for f in files)
    return {
        "manifest_version": MANIFEST_VERSION,
        "dataset": {
            "repo_id": cfg.repo_id,
            "repo_type": cfg.repo_type,
            "revision": cfg.revision,
            "license_tag": revision_info.get("license"),
            "gated": revision_info.get("gated"),
            "hub_last_modified": revision_info.get("last_modified"),
            "file_format": "parquet",
        },
        "metadata_fetched_at_utc": fetched_at.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "metadata_source": "Hugging Face Hub API (revision, tree) - metadata only",
        "selection": {
            "seed": cfg.selection_seed,
            "months": list(cfg.months),
            "shards_per_month": cfg.shards_per_month,
            "method": SELECTION_METHOD,
        },
        "months": months,
        "files": files,
        "total_bytes": total,
        "budget_bytes": cfg.budget_bytes,
        "license_review": {
            "status": "unconfirmed",
            "note": "利用条件の判断は全体管理側が行う。本 manifest は利用許諾を示さない。",
        },
        "acquisition": {"status": "not_started", "note": "取得結果は raw_dir の記録に保存する"},
    }


def selection_digest(manifest: dict[str, Any]) -> str:
    """承認対象（repo・revision・ファイル・サイズ・ハッシュ・シード・予算）の正規化ダイジェスト."""
    try:
        core = {
            "repo_id": manifest["dataset"]["repo_id"],
            "repo_type": manifest["dataset"]["repo_type"],
            "revision": manifest["dataset"]["revision"],
            "seed": manifest["selection"]["seed"],
            "budget_bytes": manifest["budget_bytes"],
            "files": [[f["path"], f["size"], f["lfs_sha256"]] for f in manifest["files"]],
        }
    except (KeyError, TypeError):
        raise ManifestError("M_STRUCTURE") from None
    text = json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode()).hexdigest()


def validate_manifest(manifest: Any, cfg: PipelineConfig) -> None:
    """manifest の内部整合性と設定との一致を検証する（不一致は ManifestError）."""
    if not isinstance(manifest, dict) or manifest.get("manifest_version") != MANIFEST_VERSION:
        raise ManifestError("M_STRUCTURE")
    ds = manifest.get("dataset")
    files = manifest.get("files")
    if not isinstance(ds, dict) or not isinstance(files, list) or not files:
        raise ManifestError("M_STRUCTURE")
    if ds.get("repo_id") != cfg.repo_id or ds.get("repo_type") != cfg.repo_type:
        raise ManifestError("M_REPO_MISMATCH")
    rev = ds.get("revision")
    if not isinstance(rev, str) or not FULL_SHA_RE.match(rev):
        raise ManifestError("M_REVISION_MISSING")
    if rev != cfg.revision:
        raise ManifestError("M_REVISION_MISMATCH")
    if manifest.get("budget_bytes") != cfg.budget_bytes:
        raise ManifestError("M_BUDGET_MISMATCH")
    sel = manifest.get("selection")
    if not isinstance(sel, dict) or sel.get("seed") != cfg.selection_seed:
        raise ManifestError("M_SEED_MISMATCH")
    per_month: dict[str, int] = {}
    seen: set[str] = set()
    for f in files:
        if not isinstance(f, dict):
            raise ManifestError("M_STRUCTURE")
        path, month = f.get("path"), f.get("month")
        if (
            not isinstance(path, str)
            or not isinstance(month, str)
            or month not in cfg.months
            or path.count("/") != 1
            or path.split("/")[0] != month
            or not SHARD_NAME_RE.match(path.split("/")[1])
            or path in seen
        ):
            raise ManifestError("M_FILE_INVALID")
        if not _is_pos_int(f.get("size")) or not SHA256_RE.match(str(f.get("lfs_sha256"))):
            raise ManifestError("M_FILE_INVALID")
        seen.add(path)
        per_month[month] = per_month.get(month, 0) + 1
    if any(per_month.get(m, 0) != cfg.shards_per_month for m in cfg.months):
        raise ManifestError("M_MONTH_COUNT")
    if manifest.get("total_bytes") != sum(f["size"] for f in files):
        raise ManifestError("M_TOTAL_MISMATCH")
    # 月別の集計値（選定ファイル数・容量）と files の一致（ML00D1-R1 P03）
    months = manifest.get("months")
    if not isinstance(months, dict) or sorted(months) != sorted(cfg.months):
        raise ManifestError("M_MONTH_STATS")
    for m in cfg.months:
        stats = months[m]
        selected = [f for f in files if f["month"] == m]
        if (
            not isinstance(stats, dict)
            or stats.get("selected_shards") != len(selected)
            or stats.get("selected_bytes") != sum(f["size"] for f in selected)
            or not _is_nonneg_int(stats.get("available_shards"))
            or stats["available_shards"] < len(selected)
            or not _is_nonneg_int(stats.get("available_bytes"))
            or stats["available_bytes"] < stats["selected_bytes"]
        ):
            raise ManifestError("M_MONTH_STATS")
    if sel.get("months") != list(cfg.months) or sel.get("shards_per_month") != cfg.shards_per_month:
        raise ManifestError("M_SELECTION_MISMATCH")
    # ライセンス表記（Hub の license タグ）が設定・承認対象の利用条件と一致すること。
    # 選定ダイジェストには含めず（既存の承認対象ダイジェストを維持）、別の検証項目とする。
    if ds.get("license_tag") != cfg.license:
        raise ManifestError("M_LICENSE_MISMATCH")


def _is_nonneg_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def load_manifest(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_manifest)
    except FileNotFoundError:
        raise ManifestError("M_NOT_FOUND") from None
    except (ValueError, UnicodeDecodeError):
        raise ManifestError("M_STRUCTURE") from None
    except OSError:
        raise ManifestError("M_UNREADABLE") from None


def _reject_manifest(_name: str) -> Any:
    raise ManifestError("M_STRUCTURE")


def write_json_atomic(path: Path, payload: Any, root: Path | None = None) -> None:
    """JSON を原子的に書き込む（一意な一時ファイル → fsync → os.replace → ディレクトリ fsync）.

    root を渡すと、root から保存先までにシンボリックリンクがないことを確認する。
    """
    path = Path(path)
    fsutil.atomic_write_json(Path(root) if root is not None else path.parent, path, payload)


def fetch_and_build_manifest(
    cfg: PipelineConfig, opener: Any | None = None, now: dt.datetime | None = None
) -> dict[str, Any]:
    opener = opener or metadata_opener()
    budget = MetadataBudget(
        max_bytes=min(METADATA_TOTAL_MAX_BYTES, cfg.metadata_max_bytes * (1 + MAX_PAGES * 12)),
        max_requests=1 + MAX_PAGES * len(cfg.months),
    )
    info = fetch_revision_info(cfg, opener, budget)
    entries = {m: fetch_month_tree(cfg, m, opener, budget) for m in cfg.months}
    return build_manifest(cfg, info, entries, now or dt.datetime.now(dt.UTC))


# ---------------------------------------------------------------- 承認ゲート
#
# 承認ゲートは誤操作を防ぐためのローカル制御であり、利用許諾そのものでも、強固な
# セキュリティ境界でもない（ファイルを書き換えれば通過できる）。承認の実体は、全体管理側が
# レビューした承認ファイルの変更（PR 等）であり、環境変数や実行引数だけでは承認済みにならない。

GATE_MESSAGES = {
    "G_APPROVAL_FILE": "承認ファイルが見つからない、または解析できません",
    "G_NOT_APPROVED": "取得が承認されていません（status != approved）",
    "G_LICENSE_UNCONFIRMED": "利用条件の確認が完了していません",
    "G_REVISION": "承認された revision と manifest／設定の revision が一致しません",
    "G_MANIFEST": "承認された manifest ダイジェストと現在の manifest が一致しません",
    "G_BUDGET": "承認された予算と設定の予算が一致しません",
    "G_OVER_BUDGET": "manifest の合計サイズが承認予算を超えています",
    "G_APPROVER": "承認者・承認日時・承認記録が記入されていません",
    "G_APPROVED_AT": "承認日時が有効な UTC 日時（YYYY-MM-DDTHH:MM:SSZ）ではありません",
    "G_LICENSE_TAG": "承認されたライセンス表記と manifest／設定のライセンス表記が一致しません",
}
APPROVED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def load_approval(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None  # 見つからない・読めない・解析できない → G_APPROVAL_FILE
    return data if isinstance(data, dict) else None


def check_gate(
    cfg: PipelineConfig, manifest: dict[str, Any], approval: dict[str, Any] | None
) -> list[str]:
    """承認ゲートの不合格理由（コード）を返す。空なら合格."""
    if approval is None:
        return ["G_APPROVAL_FILE"]
    failures: list[str] = []
    if approval.get("status") != APPROVED:
        failures.append("G_NOT_APPROVED")
    if approval.get("license_review_status") != LICENSE_CONFIRMED:
        failures.append("G_LICENSE_UNCONFIRMED")
    rev = manifest.get("dataset", {}).get("revision")
    if approval.get("approved_revision") != cfg.revision or rev != cfg.revision:
        failures.append("G_REVISION")
    try:
        digest = selection_digest(manifest)
    except ManifestError:
        digest = None
    if digest is None or approval.get("approved_manifest_digest") != digest:
        failures.append("G_MANIFEST")
    approved_budget = approval.get("approved_budget_bytes")
    if approved_budget != cfg.budget_bytes:
        failures.append("G_BUDGET")
    total = manifest.get("total_bytes")
    if not _is_pos_int(approved_budget) or not _is_pos_int(total) or total > approved_budget:
        failures.append("G_OVER_BUDGET")
    for key in ("approved_by", "approved_at_utc", "approval_reference"):
        value = approval.get(key)
        if not isinstance(value, str) or not value.strip():
            failures.append("G_APPROVER")
            break
    if not valid_approved_at(approval.get("approved_at_utc")):
        failures.append("G_APPROVED_AT")
    # ライセンス表記の変更で以前の承認をそのまま使えないよう、承認時の表記と照合する（P03）
    tag = manifest.get("dataset", {}).get("license_tag") if isinstance(manifest, dict) else None
    if (
        approval.get("approved_license_tag") != cfg.license
        or tag != cfg.license
        or not isinstance(tag, str)
    ):
        failures.append("G_LICENSE_TAG")
    return failures


def valid_approved_at(value: Any, now: dt.datetime | None = None) -> bool:
    """承認日時: 末尾 Z の UTC、実在する日時、manifest の想定期間内（2026 年以降・未来でない）."""
    if not isinstance(value, str) or not APPROVED_AT_RE.match(value):
        return False
    try:
        parsed = dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
    except ValueError:
        return False
    now = now or dt.datetime.now(dt.UTC)
    return dt.datetime(2026, 1, 1, tzinfo=dt.UTC) <= parsed <= now + dt.timedelta(minutes=5)
