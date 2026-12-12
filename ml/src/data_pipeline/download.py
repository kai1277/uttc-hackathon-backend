"""manifest に記載されたシャードのファイル単位取得（既定は dry-run）.

取得経路: 標準ライブラリ urllib で revision 固定の resolve URL をストリーミング取得する。
- huggingface_hub の hf_hub_download は独自のキャッシュ・再開・再試行（Xet 経由を含む）を行い、
  アプリ側で受信バイト数の上限を強制できないため採用しない。
- 予算・計上の対象は**アプリケーションに渡された HTTP 本文のバイト数**である。HTTP ヘッダー、TLS、
  OS・ライブラリの先読み、リダイレクト応答（本文は読まずに閉じる）を含むネットワーク全体の物理通信量を
  保証するものではない。
- 自動リトライ・再開取得はしない。途中で失敗したら .part を削除して停止する。

排他制御と累積予算（ML00D1-R1-02 / R1-06）:
1. 通信前に承認ゲート・manifest・既存ファイルを確認する（dry-run はここまで。通信しない）。
2. 実取得では、まず保存先の排他ロック（O_EXCL で作成するロックファイル）を取得し、ロック取得後に
   承認状態・manifest（再読込できる場合は再読込してダイジェストを照合）・既存ファイル・取得記録・
   累積取得量・未取得ファイル・残予算をすべて再計算する。ロック取得前の計画は実行しない。
3. ファイルごとに「予約」（期待サイズ。長さ不明の chunked 応答で終端確認の 1 バイトが必要な場合は
   +1 バイト）を取得記録に永続化（原子的書き込み + fsync）してから通信する。
4. 受信後、受信量（アプリに渡されたバイト数）を累積に加算し、予約を解除して記録を確定する。
   受信量を確定できない想定外の例外では、予約分を全額消費したものとして記録する。
5. プロセスが異常終了すると、ロックファイルと予約が残る。次回の取得は D_LOCKED /
   D_RESERVATION_PENDING で停止し、`download --recover`（ロック所有プロセスの不在を確認し、
   予約分を全額消費として精算する）を実行するまで再開しない。記録を削除して予算を初期化する
   手順は設けない（記録がないのに既存ファイル・途中ファイルがある場合は停止する）。
"""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import stat
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import fsutil
from .config import FULL_SHA_RE, PipelineConfig
from .http_safety import (
    CHUNKED,
    LENGTH,
    HttpSafetyError,
    check_response_framing,
    validate_https_url,
)
from .manifest import (
    HUB,
    ManifestError,
    check_gate,
    selection_digest,
    validate_manifest,
)

RECORD_NAME = "acquisition_record.json"
LOCK_NAME = ".acquire.lock"
RECORD_VERSION = 2
MAX_REDIRECTS = 3
ALLOWED_HOST_SUFFIXES = (".hf.co", ".huggingface.co")
ALLOWED_HOSTS = ("huggingface.co",)
UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
FILE_STATUSES = ("pending", "verified", "failed")
RUN_OUTCOMES = ("running", "completed", "failed", "aborted_recovered")

DOWNLOAD_ERRORS = {
    "D_GATE": "承認ゲートを通過していないため取得しません",
    "D_DRY_RUN": "dry-run のため取得しません",
    "D_PATH": "保存先が許可ディレクトリの外になるか、シンボリックリンクを含むため中止しました",
    "D_EXISTING_MISMATCH": "既存ファイルのサイズ／ハッシュが manifest と不一致（手動で確認）",
    "D_BUDGET": "取得予算を超えるため開始しません",
    "D_LOCKED": "別の取得処理が実行中、または前回のロックが残っています（README の復旧手順を参照）",
    "D_HTTP": "HTTP エラー応答（本文は読んでいません）",
    "D_REDIRECT": "許可されていないリダイレクト先、ループ、または回数超過（本文は読んでいません）",
    "D_TIMEOUT": "タイムアウト（再試行しません）",
    "D_NETWORK": "通信エラー（再試行しません）",
    "D_PROTOCOL": "HTTP 応答を解析できません（内容は出力しません）",
    "D_FRAMING": "本文長の情報が不正・矛盾、または終端を判定できない応答です",
    "D_ENCODING": "想定外の Content-Encoding です",
    "D_URL": "取得 URL が許可されていません（通信していません）",
    "D_LENGTH_HEADER": "Content-Length が期待サイズと一致しません",
    "D_TRUNCATED": "本文が期待サイズより短いまま終了しました",
    "D_OVERSIZE": "本文が期待サイズを超えています",
    "D_HASH": "SHA-256 が manifest と一致しません",
    "D_IO": "ローカルファイルの書き込みエラー",
    "D_IO_READ": "ローカルファイルの読み込みエラー",
    "D_RECORD": "取得記録が壊れている・内部矛盾がある、または別の manifest のもの（手動で確認）",
    "D_RECORD_MISSING": "取得記録がないのに既存ファイル・途中ファイルがあります（手動で確認）",
    "D_RECORD_MISMATCH": "取得記録と既存ファイルが一致しません（手動で確認）",
    "D_RECORD_WRITE": "取得記録を書き込めませんでした（予約分は未精算のまま残ります）",
    "D_RESERVATION_PENDING": "前回の取得が異常終了し予約が未精算です（download --recover を実行）",
    "D_STALE_PLAN": "ロック取得前後で manifest の内容が変化しました",
    "D_INTERNAL": "想定外のエラー（予約分は消費扱いで記録しました）",
    "D_MISSING": "取得済みとして検証できるローカルファイルがありません",
}


class DownloadError(Exception):
    def __init__(self, code: str, path: str | None = None, status: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.path = path
        self.status = status


@dataclass
class FileResult:
    path: str
    status: str  # downloaded | already_present | planned | failed
    expected_size: int
    bytes_received: int = 0
    local_sha256: str | None = None
    verified: bool = False
    error: str | None = None


@dataclass
class AcquisitionResult:
    executed: bool
    gate_failures: list[str]
    files: list[FileResult] = field(default_factory=list)
    bytes_received: int = 0
    prior_bytes_received: int = 0


def _utc(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC).strftime(UTC_FORMAT)


# ---------------------------------------------------------------- URL・リダイレクト


def is_allowed_url(url: str) -> bool:
    try:
        validate_https_url(url, ALLOWED_HOSTS, ALLOWED_HOST_SUFFIXES)
    except HttpSafetyError:
        return False
    return True


class _Redirect(Exception):
    """リダイレクト応答（本文は読まずに閉じた）。Location は内部でのみ使い、出力しない."""

    def __init__(self, status: int | None, location: str | None) -> None:
        super().__init__("redirect")
        self.status = status
        self.location = location


class _AllowlistRedirect(urllib.request.HTTPRedirectHandler):
    """自動リダイレクトを無効化する.

    標準の HTTPRedirectHandler は追従時にリダイレクト応答の本文をサイズ指定なしで read() する。
    ここでは本文を読まずに閉じ、Location を _Redirect として返す。追従するかどうか（許可ホスト・
    https・既定ポート・認証情報なし・ループなし・最大 MAX_REDIRECTS 回）は _transfer が判断する。
    """

    max_redirections = MAX_REDIRECTS

    def _signal(self, req, fp, code, msg, headers):
        locations = []
        if headers is not None:
            getter = getattr(headers, "get_all", None)
            locations = (getter("Location") or []) if getter else [headers.get("Location")]
        try:
            if fp is not None:
                fp.close()
        finally:
            location = locations[0] if len(set(locations)) == 1 else None
            raise _Redirect(code if isinstance(code, int) else None, location)

    http_error_301 = http_error_302 = http_error_303 = _signal
    http_error_307 = http_error_308 = _signal

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_allowed_url(newurl):
            raise DownloadError("D_REDIRECT")
        raise _Redirect(code if isinstance(code, int) else None, newurl)


def download_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_AllowlistRedirect)


def resolve_url(cfg: PipelineConfig, rel_path: str) -> str:
    quoted = urllib.parse.quote(rel_path, safe="/")
    return f"{HUB}/{cfg.repo_type}s/{cfg.repo_id}/resolve/{cfg.revision}/{quoted}"


# ---------------------------------------------------------------- 保存先


def local_path_for(base: Path, rel_path: str, trusted_root: Path | None = None) -> Path:
    """manifest のパスを base 配下に字句的に解決する.

    絶対パス・``..``・バックスラッシュを拒否し、trusted_root（既定は base）から保存先までの
    既存要素に    シンボリックリンクがあれば拒否する（許可範囲内を指すリンクも一律に拒否）。
    """
    try:
        parts = fsutil.relative_parts(rel_path)
    except fsutil.PathSafetyError:
        raise DownloadError("D_PATH", rel_path) from None
    base = Path(base)
    target = base.joinpath(*parts)
    root = Path(trusted_root) if trusted_root is not None else base
    try:
        fsutil.under(base, target)
        fsutil.check_no_symlinks(root, target)
    except fsutil.PathSafetyError:
        raise DownloadError("D_PATH", rel_path) from None
    return target


def _part_path(target: Path) -> Path:
    return target.with_name(target.name + ".part")


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return h.hexdigest()


def _check_existing(cfg: PipelineConfig, target: Path, entry: dict[str, Any]) -> FileResult | None:
    try:
        st = fsutil.regular_file_or_none(cfg.ml_root, target)
    except fsutil.PathSafetyError:
        raise DownloadError("D_PATH", entry["path"]) from None
    if st is None:
        return None
    try:
        digest = sha256_file(target) if st.st_size == entry["size"] else None
    except OSError:
        raise DownloadError("D_IO_READ", entry["path"]) from None
    if st.st_size != entry["size"] or digest != entry["lfs_sha256"]:
        raise DownloadError("D_EXISTING_MISMATCH", entry["path"])
    return FileResult(entry["path"], "already_present", entry["size"], 0, digest, verified=True)


def _exists_no_follow(cfg: PipelineConfig, path: Path) -> bool:
    try:
        fsutil.check_no_symlinks(cfg.ml_root, path)
    except fsutil.PathSafetyError:
        raise DownloadError("D_PATH") from None
    return os.path.lexists(path)


def plan_downloads(cfg: PipelineConfig, manifest: dict[str, Any]) -> list[FileResult]:
    """通信せずに、各ファイルの予定（既存で検証済みか、取得予定か）を返す."""
    base = cfg.revision_raw_dir
    results = []
    for entry in manifest["files"]:
        target = local_path_for(base, entry["path"], cfg.ml_root)
        existing = _check_existing(cfg, target, entry)
        results.append(existing or FileResult(entry["path"], "planned", entry["size"]))
    return results


# ---------------------------------------------------------------- ロック


def _lock_path(cfg: PipelineConfig) -> Path:
    return cfg.revision_raw_dir / LOCK_NAME


def _acquire_lock(cfg: PipelineConfig) -> tuple[Path, str]:
    """O_EXCL でロックファイルを作成する（既存なら D_LOCKED）。所有者情報を書き込む."""
    base = cfg.revision_raw_dir
    try:
        fsutil.safe_mkdir(cfg.ml_root, base)
        lock = _lock_path(cfg)
        fsutil.check_no_symlinks(cfg.ml_root, lock)
    except fsutil.PathSafetyError:
        raise DownloadError("D_PATH") from None
    except OSError:
        raise DownloadError("D_IO") from None
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _NOFOLLOW, 0o600)
    except FileExistsError:
        raise DownloadError("D_LOCKED") from None
    except OSError as e:
        raise DownloadError("D_LOCKED" if e.errno == errno.ELOOP else "D_IO") from None
    token = secrets.token_hex(16)
    owner = {"pid": os.getpid(), "host": socket.gethostname(), "token": token, "at": _utc()}
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(owner))
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        _remove_lock(lock, None)
        raise DownloadError("D_IO") from None
    fsutil.fsync_dir(base)
    return lock, token


def _read_lock_owner(lock: Path) -> dict[str, Any] | None:
    try:
        fd = os.open(lock, os.O_RDONLY | _NOFOLLOW)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            owner = json.loads(f.read(4096))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(owner, dict) or not isinstance(owner.get("token"), str):
        return None
    return owner


def _remove_lock(lock: Path, token: str | None) -> None:
    """自分のトークンのロックだけを削除する（他プロセスのロックは消さない）."""
    if token is not None:
        owner = _read_lock_owner(lock)
        if owner is None or owner.get("token") != token:
            return
    try:
        os.unlink(lock)
    except OSError:
        pass


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return True  # 判定できない場合は生存とみなす（安全側）
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


# ---------------------------------------------------------------- 取得記録


def _record_path(cfg: PipelineConfig) -> Path:
    return cfg.revision_raw_dir / RECORD_NAME


def new_record(cfg: PipelineConfig, manifest: dict[str, Any], now: dt.datetime | None) -> dict:
    return {
        "record_version": RECORD_VERSION,
        "recorded_at_utc": _utc(now),
        "repo_id": cfg.repo_id,
        "repo_type": cfg.repo_type,
        "revision": cfg.revision,
        "manifest_digest": selection_digest(manifest),
        "budget_bytes": cfg.budget_bytes,
        "unit": "HTTP body bytes delivered to the application",
        "cumulative_bytes_received": 0,
        "bytes_received": 0,
        "reservation": None,
        "runs": [],
        "files": [
            {
                "path": f["path"],
                "status": "pending",
                "expected_size": f["size"],
                "sha256": None,
                "bytes_received": 0,
                "error": None,
            }
            for f in manifest["files"]
        ],
    }


def _is_int(v: Any, minimum: int = 0) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= minimum


def validate_record(record: Any, cfg: PipelineConfig, manifest: dict[str, Any]) -> None:
    """取得記録の必須項目・型・値域・内部整合性と、manifest・revision・予算との対応を検証する."""
    bad = DownloadError("D_RECORD")
    if not isinstance(record, dict) or record.get("record_version") != RECORD_VERSION:
        raise bad
    expected = {
        "repo_id": cfg.repo_id,
        "repo_type": cfg.repo_type,
        "revision": cfg.revision,
        "manifest_digest": selection_digest(manifest),
        "budget_bytes": cfg.budget_bytes,
    }
    if any(record.get(k) != v for k, v in expected.items()):
        raise bad
    if not isinstance(record.get("revision"), str) or not FULL_SHA_RE.match(record["revision"]):
        raise bad
    if not isinstance(record.get("recorded_at_utc"), str) or not _UTC_RE.match(
        record["recorded_at_utc"]
    ):
        raise bad
    cumulative = record.get("cumulative_bytes_received")
    if not _is_int(cumulative) or not _is_int(record.get("bytes_received")):
        raise bad
    runs = record.get("runs")
    if not isinstance(runs, list):
        raise bad
    running = 0
    run_ids = set()
    for i, run in enumerate(runs):
        if not isinstance(run, dict):
            raise bad
        consumed, after = run.get("bytes_consumed"), run.get("cumulative_after")
        rid = run.get("run_id")
        if (
            not isinstance(rid, str)
            or not rid
            or rid in run_ids
            or not _is_int(consumed)
            or after != running + consumed
            or run.get("outcome") not in RUN_OUTCOMES
            or (run["outcome"] == "running" and i != len(runs) - 1)
        ):
            raise bad  # 累積の減少・内部矛盾
        run_ids.add(rid)
        running = after
    if cumulative != running:
        raise bad
    if record["bytes_received"] != (runs[-1]["bytes_consumed"] if runs else 0):
        raise bad
    reservation = record.get("reservation")
    paths = [f["path"] for f in manifest["files"]]
    if reservation is not None:
        if (
            not isinstance(reservation, dict)
            or reservation.get("path") not in paths
            or not _is_int(reservation.get("reserved_bytes"), 1)
            or not runs
            or reservation.get("run_id") != runs[-1]["run_id"]
            or runs[-1]["outcome"] != "running"
        ):
            raise bad
    files = record.get("files")
    if (
        not isinstance(files, list)
        or [f.get("path") if isinstance(f, dict) else None for f in files] != paths
    ):
        raise bad
    verified_bytes = 0
    for entry, f in zip(manifest["files"], files, strict=True):
        if (
            f.get("status") not in FILE_STATUSES
            or f.get("expected_size") != entry["size"]
            or not _is_int(f.get("bytes_received"))
        ):
            raise bad
        if f["status"] == "verified":
            if f.get("sha256") != entry["lfs_sha256"]:
                raise bad
            verified_bytes += entry["size"]
        elif f.get("sha256") is not None:
            raise bad
    if verified_bytes > cumulative:
        raise bad  # 検証済みファイルの合計が累積受信量を超えることはない


def load_record(cfg: PipelineConfig, manifest: dict[str, Any]) -> dict[str, Any] | None:
    path = _record_path(cfg)
    try:
        st = fsutil.regular_file_or_none(cfg.ml_root, path)
    except fsutil.PathSafetyError:
        raise DownloadError("D_PATH") from None
    if st is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            record = json.loads(f.read(16 * 1024 * 1024), parse_constant=_reject_record)
    except DownloadError:
        raise
    except (ValueError, UnicodeDecodeError):
        raise DownloadError("D_RECORD") from None
    except OSError:
        raise DownloadError("D_IO_READ") from None
    validate_record(record, cfg, manifest)
    return record


def _reject_record(_name: str) -> Any:
    raise DownloadError("D_RECORD")


def save_record(
    cfg: PipelineConfig, manifest: dict[str, Any], record: dict[str, Any], now: dt.datetime | None
) -> None:
    """取得記録を検証してから原子的に書き込む（累積の減少は書き込まない）."""
    record["recorded_at_utc"] = _utc(now)
    validate_record(record, cfg, manifest)
    path = _record_path(cfg)
    try:
        on_disk = load_record(cfg, manifest)
    except DownloadError:
        on_disk = None
    if on_disk is not None and (
        on_disk["cumulative_bytes_received"] > record["cumulative_bytes_received"]
    ):
        raise DownloadError("D_RECORD")
    try:
        fsutil.atomic_write_json(cfg.ml_root, path, record)
    except fsutil.PathSafetyError:
        raise DownloadError("D_PATH") from None
    except (OSError, ValueError):
        raise DownloadError("D_RECORD_WRITE") from None


def previous_bytes_received(cfg: PipelineConfig, manifest: dict[str, Any]) -> int:
    """同じ manifest ダイジェストの取得記録から累積受信量を読む（記録が壊れていれば停止）."""
    record = load_record(cfg, manifest)
    return 0 if record is None else record["cumulative_bytes_received"]


def _consume(record: dict[str, Any], amount: int) -> None:
    run = record["runs"][-1]
    run["bytes_consumed"] += amount
    run["cumulative_after"] += amount
    record["cumulative_bytes_received"] += amount
    record["bytes_received"] = run["bytes_consumed"]


# ---------------------------------------------------------------- 本文の読み取り


def _open(opener: Any, url: str, timeout: float, path: str) -> Any:
    req = urllib.request.Request(url, headers={"Accept-Encoding": "identity"}, method="GET")
    try:
        return opener.open(req, timeout=timeout)
    except (_Redirect, DownloadError):
        raise
    except urllib.error.HTTPError as e:
        status = e.code if isinstance(e.code, int) else None
        e.close()  # エラー本文は読まない
        code = "D_REDIRECT" if status is not None and 300 <= status < 400 else "D_HTTP"
        raise DownloadError(code, path, status) from None
    except (TimeoutError, socket.timeout):
        raise DownloadError("D_TIMEOUT", path) from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, DownloadError):
            raise e.reason from None
        if isinstance(e.reason, (TimeoutError, socket.timeout)):
            raise DownloadError("D_TIMEOUT", path) from None
        raise DownloadError("D_NETWORK", path) from None
    except OSError:  # RemoteDisconnected（ConnectionResetError でもある）を含む
        raise DownloadError("D_NETWORK", path) from None
    except http.client.HTTPException:  # BadStatusLine・LineTooLong 等（内容は出力しない）
        raise DownloadError("D_PROTOCOL", path) from None
    except ValueError:
        raise DownloadError("D_PROTOCOL", path) from None


def _read(resp: Any, n: int, fr: FileResult) -> bytes:
    """正の上限 n で 1 回読む。アプリに渡されたバイト数（部分本文を含む）を fr に計上する."""
    if n <= 0:
        raise DownloadError("D_BUDGET", fr.path)  # 上限 0 以下の read は要求しない
    try:
        chunk = resp.read(n)
    except http.client.IncompleteRead as e:
        partial = e.partial if isinstance(e.partial, (bytes, bytearray)) else b""
        fr.bytes_received += len(partial)  # この呼び出し分のみ（前回までは計上済み）
        raise DownloadError("D_TRUNCATED", fr.path) from None
    except http.client.HTTPException:
        raise DownloadError("D_PROTOCOL", fr.path) from None
    except (TimeoutError, socket.timeout):
        raise DownloadError("D_TIMEOUT", fr.path) from None
    except OSError:
        raise DownloadError("D_NETWORK", fr.path) from None
    except ValueError:  # 不正なチャンクサイズ行
        raise DownloadError("D_PROTOCOL", fr.path) from None
    if not isinstance(chunk, (bytes, bytearray)):
        raise DownloadError("D_PROTOCOL", fr.path)
    fr.bytes_received += len(chunk)
    if len(chunk) > n:
        raise DownloadError("D_OVERSIZE", fr.path)
    return bytes(chunk)


def _follow(opener: Any, url: str, cfg: PipelineConfig, path: str) -> Any:
    """最大 MAX_REDIRECTS 回まで、許可した https ホストへの遷移のみ明示的に追従する."""
    visited = {url}
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        if not is_allowed_url(current):
            raise DownloadError("D_URL" if current == url else "D_REDIRECT", path)
        try:
            return _open(opener, current, cfg.timeout_seconds, path), current
        except _Redirect as r:
            if not isinstance(r.location, str) or not r.location:
                raise DownloadError("D_REDIRECT", path, r.status) from None
            nxt = urllib.parse.urljoin(current, r.location)
            if not is_allowed_url(nxt) or nxt in visited:
                raise DownloadError("D_REDIRECT", path, r.status) from None  # 許可外・ループ
            visited.add(nxt)
            current = nxt
    raise DownloadError("D_REDIRECT", path)  # 回数超過


def _transfer(
    opener: Any,
    url: str,
    part: Path,
    entry: dict[str, Any],
    cfg: PipelineConfig,
    reserved: int,
    fr: FileResult,
) -> str:
    """1 ファイルを .part に取得し SHA-256 を返す。読み取りは予約量 reserved を超えない."""
    expected = entry["size"]
    resp, final_url = _follow(opener, url, cfg, entry["path"])
    h = hashlib.sha256()
    with resp:
        status = getattr(resp, "status", None)
        if status != 200:
            code = "D_REDIRECT" if isinstance(status, int) and 300 <= status < 400 else "D_HTTP"
            raise DownloadError(code, entry["path"], status if isinstance(status, int) else None)
        reported = getattr(resp, "url", None) or final_url  # urllib が設定する最終 URL
        if not is_allowed_url(reported):
            raise DownloadError("D_REDIRECT", entry["path"])
        try:
            mode, length = check_response_framing(resp)
        except HttpSafetyError as e:
            code = "D_ENCODING" if e.code == "H_ENCODING" else "D_FRAMING"
            raise DownloadError(code, entry["path"]) from None
        if mode == LENGTH and length != expected:
            raise DownloadError("D_LENGTH_HEADER", entry["path"])
        # chunked は終端確認に 1 バイトの追加 read が必要。その分の予約がなければ読まずに拒否
        need = expected + (1 if mode == CHUNKED else 0)
        if need > reserved:
            raise DownloadError("D_BUDGET", entry["path"])
        try:
            fd = fsutil.open_new_file(cfg.ml_root, part)
        except fsutil.PathSafetyError:
            raise DownloadError("D_PATH", entry["path"]) from None
        except OSError:
            raise DownloadError("D_IO", entry["path"]) from None
        with os.fdopen(fd, "wb") as out:
            got = 0
            while got < expected:
                n = min(cfg.chunk_bytes, expected - got, reserved - fr.bytes_received)
                chunk = _read(resp, n, fr)
                if not chunk:
                    raise DownloadError("D_TRUNCATED", entry["path"])
                got += len(chunk)
                h.update(chunk)
                try:
                    out.write(chunk)
                except OSError:
                    raise DownloadError("D_IO", entry["path"]) from None
            if mode == CHUNKED:
                # 終端チャンクまで読み、余分な本文がないことを確認する（予約済みの 1 バイトのみ）
                if _read(resp, 1, fr):
                    raise DownloadError("D_OVERSIZE", entry["path"])
            else:
                remaining = getattr(resp, "length", None)
                if remaining not in (None, 0):
                    raise DownloadError("D_FRAMING", entry["path"])
            try:
                out.flush()
                os.fsync(out.fileno())
            except OSError:
                raise DownloadError("D_IO", entry["path"]) from None
    return h.hexdigest()


# ---------------------------------------------------------------- 取得


def acquire(
    cfg: PipelineConfig,
    manifest: dict[str, Any],
    approval: dict[str, Any] | None,
    *,
    execute: bool = False,
    opener: Any | None = None,
    now: dt.datetime | None = None,
    reload: Callable[[], tuple[dict[str, Any], dict[str, Any] | None]] | None = None,
) -> AcquisitionResult:
    """承認ゲートを検査し、execute=True かつ合格時のみ取得する。失敗時は DownloadError.

    dry-run（execute=False）は通信せず、ローカルの計画だけを返す。実取得時はロック取得後に
    すべてを再確認するため、dry-run の結果を再確認の省略に使わない。
    reload: ロック取得後に manifest・承認ファイルを再読込する関数（CLI はファイルから読む）。
    """
    validate_manifest(manifest, cfg)
    gate = check_gate(cfg, manifest, approval)
    planned = plan_downloads(cfg, manifest)
    result = AcquisitionResult(executed=False, gate_failures=gate, files=planned)
    if not execute:
        return result
    if gate:
        raise DownloadError("D_GATE")
    lock, token = _acquire_lock(cfg)
    try:
        return _acquire_locked(cfg, manifest, approval, opener, now, reload)
    finally:
        _remove_lock(lock, token)


def _acquire_locked(
    cfg: PipelineConfig,
    manifest: dict[str, Any],
    approval: dict[str, Any] | None,
    opener: Any | None,
    now: dt.datetime | None,
    reload: Callable[[], tuple[dict[str, Any], dict[str, Any] | None]] | None,
) -> AcquisitionResult:
    # --- ロック取得後の再確認（ロック前の計画は使わない）
    if reload is not None:
        fresh_manifest, approval = reload()
        validate_manifest(fresh_manifest, cfg)
        if selection_digest(fresh_manifest) != selection_digest(manifest):
            raise DownloadError("D_STALE_PLAN")
        manifest = fresh_manifest
    gate = check_gate(cfg, manifest, approval)
    if gate:
        raise DownloadError("D_GATE")
    record = load_record(cfg, manifest)
    planned = plan_downloads(cfg, manifest)
    base = cfg.revision_raw_dir
    parts_present = any(
        _exists_no_follow(cfg, _part_path(local_path_for(base, f["path"], cfg.ml_root)))
        for f in manifest["files"]
    )
    if record is None:
        if parts_present or any(fr.status == "already_present" for fr in planned):
            raise DownloadError("D_RECORD_MISSING")
        record = new_record(cfg, manifest, now)
    else:
        if record["reservation"] is not None:
            raise DownloadError("D_RESERVATION_PENDING")
        for fr, rec in zip(planned, record["files"], strict=True):
            if fr.status == "already_present" and rec["status"] != "verified":
                raise DownloadError("D_RECORD_MISMATCH", fr.path)
            if fr.status == "planned" and rec["status"] == "verified":
                rec["status"], rec["sha256"] = "pending", None  # 利用者が削除した → 再取得対象

    prior = record["cumulative_bytes_received"]
    result = AcquisitionResult(True, [], planned, 0, prior)
    pending = [fr for fr in planned if fr.status == "planned"]
    if prior + sum(fr.expected_size for fr in pending) > cfg.budget_bytes:
        raise DownloadError("D_BUDGET")
    if not pending:
        return result

    run_id = secrets.token_hex(8)
    record["runs"].append(
        {
            "run_id": run_id,
            "started_at_utc": _utc(now),
            "ended_at_utc": None,
            "bytes_consumed": 0,
            "cumulative_after": prior,
            "outcome": "running",
        }
    )
    record["bytes_received"] = 0
    save_record(cfg, manifest, record, now)

    entries = {e["path"]: e for e in manifest["files"]}
    index = {f["path"]: i for i, f in enumerate(manifest["files"])}
    opener = opener or download_opener()
    for fr in pending:
        entry = entries[fr.path]
        rec = record["files"][index[fr.path]]
        target = local_path_for(base, fr.path, cfg.ml_root)
        part = _part_path(target)
        try:
            fsutil.safe_mkdir(cfg.ml_root, target.parent)
            fsutil.remove_if_exists(cfg.ml_root, part)  # 前回の不完全ファイルは採用しない
        except fsutil.PathSafetyError:
            raise DownloadError("D_PATH", fr.path) from None
        except OSError:
            raise DownloadError("D_IO", fr.path) from None
        remaining = cfg.budget_bytes - record["cumulative_bytes_received"]
        if entry["size"] > remaining:
            raise DownloadError("D_BUDGET", fr.path)
        reserved = min(entry["size"] + 1, remaining)  # +1 は chunked の終端確認用（予算内のみ）
        record["reservation"] = {
            "path": fr.path,
            "reserved_bytes": reserved,
            "run_id": run_id,
            "started_at_utc": _utc(now),
        }
        save_record(cfg, manifest, record, now)  # 予約を永続化してから通信する

        error: DownloadError | None = None
        digest = None
        try:
            digest = _transfer(opener, resolve_url(cfg, fr.path), part, entry, cfg, reserved, fr)
            if digest != entry["lfs_sha256"]:
                raise DownloadError("D_HASH", fr.path)
            try:
                os.replace(part, target)
                fsutil.fsync_dir(target.parent)
            except OSError:
                raise DownloadError("D_IO", fr.path) from None
        except DownloadError as e:
            error = e
            consumed = fr.bytes_received
        except Exception:
            error = DownloadError("D_INTERNAL", fr.path)
            consumed = max(fr.bytes_received, reserved)  # 受信量を確定できない → 予約分を消費
        else:
            consumed = fr.bytes_received
        # BaseException（中断等）では精算せず、予約を残したまま終了する（--recover で消費扱い）

        _consume(record, consumed)
        result.bytes_received += consumed
        record["reservation"] = None
        rec["bytes_received"] = fr.bytes_received
        if error is None:
            fr.status, fr.local_sha256, fr.verified = "downloaded", digest, True
            rec.update(status="verified", sha256=digest, error=None)
        else:
            fr.status, fr.error = "failed", error.code
            rec.update(status="failed", sha256=None, error=error.code)
            try:
                fsutil.remove_if_exists(cfg.ml_root, part)
            except (OSError, fsutil.PathSafetyError):
                pass  # 次回の取得時に破棄する（採用しない）
            record["runs"][-1].update(outcome="failed", ended_at_utc=_utc(now))
        save_record(cfg, manifest, record, now)
        if error is not None:
            raise error  # 異常応答後は後続ファイルの取得を開始しない
    record["runs"][-1].update(outcome="completed", ended_at_utc=_utc(now))
    save_record(cfg, manifest, record, now)
    return result


def recover_aborted(
    cfg: PipelineConfig, manifest: dict[str, Any], now: dt.datetime | None = None
) -> dict[str, Any]:
    """異常終了した取得の予約を精算する（追加予算は発生させず、予約分を全額消費として記録）.

    - ロックファイルがあり、所有者情報が読めない・別ホスト・同じホストで生存中のプロセスの場合は
      D_LOCKED で停止する（手動確認が必要。README の復旧手順）。
    - 取得記録がない場合は精算対象がない（既存ファイルがあれば D_RECORD_MISSING）。
    """
    validate_manifest(manifest, cfg)
    lock = _lock_path(cfg)
    stale_copy: Path | None = None
    if _exists_no_follow(cfg, lock):
        owner = _read_lock_owner(lock)
        if (
            owner is None
            or owner.get("host") != socket.gethostname()
            or _pid_alive(owner.get("pid"))
        ):
            raise DownloadError("D_LOCKED")
        stale_copy = lock.with_name(f"{LOCK_NAME}.stale-{secrets.token_hex(8)}")
        try:
            os.rename(lock, stale_copy)  # 同時に復旧を試みた場合は一方のみ成功する
        except OSError:
            raise DownloadError("D_LOCKED") from None
    new_lock, token = _acquire_lock(cfg)
    try:
        record = load_record(cfg, manifest)
        summary: dict[str, Any] = {"recovered": False, "consumed_bytes": 0}
        if record is None:
            if any(fr.status == "already_present" for fr in plan_downloads(cfg, manifest)):
                raise DownloadError("D_RECORD_MISSING")
            return summary
        reservation = record["reservation"]
        if reservation is not None:
            amount = reservation["reserved_bytes"]
            _consume(record, amount)
            record["reservation"] = None
            path = reservation["path"]
            entry = next(f for f in manifest["files"] if f["path"] == path)
            rec = next(f for f in record["files"] if f["path"] == path)
            target = local_path_for(cfg.revision_raw_dir, path, cfg.ml_root)
            try:
                fsutil.remove_if_exists(cfg.ml_root, _part_path(target))
            except (OSError, fsutil.PathSafetyError):
                raise DownloadError("D_IO", path) from None
            existing = _check_existing(cfg, target, entry)  # 不一致なら D_EXISTING_MISMATCH
            if existing is not None:
                rec.update(status="verified", sha256=existing.local_sha256, error=None)
            else:
                rec.update(status="failed", sha256=None, error="D_ABORTED")
            record["runs"][-1].update(outcome="aborted_recovered", ended_at_utc=_utc(now))
            save_record(cfg, manifest, record, now)
            summary = {"recovered": True, "consumed_bytes": amount}
        elif record["runs"] and record["runs"][-1]["outcome"] == "running":
            record["runs"][-1].update(outcome="aborted_recovered", ended_at_utc=_utc(now))
            save_record(cfg, manifest, record, now)
            summary = {"recovered": True, "consumed_bytes": 0}
        summary["cumulative_bytes_received"] = record["cumulative_bytes_received"]
        summary["budget_bytes"] = cfg.budget_bytes
        return summary
    finally:
        _remove_lock(new_lock, token)
        if stale_copy is not None:
            try:
                os.unlink(stale_copy)
            except OSError:
                pass


def verified_local_files(cfg: PipelineConfig, manifest: dict[str, Any]) -> list[Path]:
    """取得記録・ローカルの SHA-256 が manifest と一致するファイルのみを返す（不一致は例外）."""
    try:
        validate_manifest(manifest, cfg)
    except ManifestError:
        raise
    record = load_record(cfg, manifest)
    if record is None:
        raise DownloadError("D_MISSING")
    if record["reservation"] is not None or (
        record["runs"] and record["runs"][-1]["outcome"] == "running"
    ):
        raise DownloadError("D_RESERVATION_PENDING")
    base = cfg.revision_raw_dir
    paths = []
    for entry, rec in zip(manifest["files"], record["files"], strict=True):
        target = local_path_for(base, entry["path"], cfg.ml_root)
        if rec["status"] != "verified" or _check_existing(cfg, target, entry) is None:
            raise DownloadError("D_MISSING", entry["path"])
        st = os.lstat(target)
        if stat.S_ISLNK(st.st_mode):
            raise DownloadError("D_PATH", entry["path"])
        paths.append(target)
    return paths
