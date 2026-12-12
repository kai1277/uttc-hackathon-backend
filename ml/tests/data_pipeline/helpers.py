"""テスト共通: 実ネットワーク遮断・一時設定・フェイク HTTP・合成シャード."""

from __future__ import annotations

import copy
import datetime as dt
import email.message
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from src.data_pipeline import config as cfg_mod
from src.data_pipeline.manifest import build_manifest, selection_digest
from src.data_pipeline.synthetic import make_event, write_shard

REVISION = "dd2b3c6f6f19d4814bb839ee6e8ab41926a14343"
OTHER_REVISION = "0" * 40
MONTHS = ["20230501", "20230601", "20230701", "20230801", "20230901", "20231001"]

RAW_CONFIG: dict[str, Any] = {
    "dataset": {
        "repo_id": "mercari-us/merrec",
        "repo_type": "dataset",
        "revision": REVISION,
        "license": "cc-by-nc-4.0",
        "months": MONTHS,
        "shards_per_month": 2,
        "selection_seed": 42,
    },
    "acquisition": {
        "budget_bytes": 10_000,
        "manifest_path": "configs/data_pipeline/merrec_manifest.json",
        "approval_path": "configs/data_pipeline/merrec_approval.toml",
        "raw_dir": "data/merrec/raw",
        "timeout_seconds": 5,
        "metadata_max_bytes": 100_000,
        "chunk_bytes": 64,
    },
    "splits": {
        "train_start": "2023-05-01T00:00:00Z",
        "valid_start": "2023-09-01T00:00:00Z",
        "test_start": "2023-10-01T00:00:00Z",
        "test_end": "2023-11-01T00:00:00Z",
    },
    "processing": {
        "interim_dir": "data/merrec/interim",
        "processed_dir": "data/merrec/processed",
        "reports_dir": "artifacts/data_pipeline",
        "pseudonym_key_path": "cache/data_pipeline/pseudonym.key",
        "data_seed": 42,
    },
    "near_duplicate": {"generic_title_max_tokens": 2, "generic_title_min_count": 50},
    "sampling": {"dev": 10, "main": 20, "compare": 40},
    "recommendation": {"sequence_fraction": 1.0},
}

_patches: list = []


def _no_network(*args, **kwargs):
    raise AssertionError("real network access attempted in tests")


def block_network() -> None:
    for target in ("socket.socket.connect", "socket.socket.connect_ex", "socket.create_connection"):
        p = mock.patch(target, _no_network)
        p.start()
        _patches.append(p)


def unblock_network() -> None:
    while _patches:
        _patches.pop().stop()


class TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def config(self, **sections: dict[str, Any]) -> cfg_mod.PipelineConfig:
        raw = copy.deepcopy(RAW_CONFIG)
        for name, values in sections.items():
            raw[name].update(values)
        return cfg_mod.from_dict(raw, ml_root=self.root)

    def shard(self, label: str, rows: list[dict[str, Any]], **kw: Any) -> tuple[str, Path]:
        return label, write_shard(self.root / "raw" / label, rows, **kw)


# ---------------------------------------------------------------- manifest・承認


def content_for(path: str, size: int) -> bytes:
    seed = hashlib.sha256(path.encode()).digest()
    return (seed * (size // len(seed) + 1))[:size]


def tree_entries(month: str, n: int, size: int = 100, extra: bool = False) -> list[dict]:
    entries = []
    for i in range(n):
        path = f"{month}/{i:012d}.parquet"
        body = content_for(path, size + i)
        entries.append(
            {
                "type": "file",
                "path": path,
                "size": len(body),
                "oid": hashlib.sha1(body).hexdigest(),
                "lfs": {"oid": hashlib.sha256(body).hexdigest(), "size": len(body)},
            }
        )
    if extra:
        entries.append({"type": "file", "path": f"{month}/README.md", "size": 3, "oid": "x"})
        entries.append({"type": "directory", "path": f"{month}/sub", "oid": "y"})
    return entries


def make_manifest(cfg: cfg_mod.PipelineConfig, n_per_month: int = 4) -> dict[str, Any]:
    entries = {m: tree_entries(m, n_per_month) for m in cfg.months}
    info = {"sha": cfg.revision, "license": "cc-by-nc-4.0", "gated": False}
    return build_manifest(cfg, info, entries, dt.datetime(2026, 12, 12, tzinfo=dt.UTC))


def approval_for(cfg: cfg_mod.PipelineConfig, manifest: dict[str, Any], **over: Any) -> dict:
    data = {
        "status": "approved",
        "license_review_status": "confirmed_by_project_management",
        "approved_revision": cfg.revision,
        "approved_manifest_digest": selection_digest(manifest),
        "approved_budget_bytes": cfg.budget_bytes,
        "approved_by": "test",
        "approved_at_utc": "2026-12-12T00:00:00Z",
        "approved_license_tag": "cc-by-nc-4.0",
        "approval_reference": "test-only",
    }
    data.update(over)
    return data


# ---------------------------------------------------------------- フェイク HTTP


class FakeResponse:
    def __init__(
        self,
        body: bytes,
        status: int = 200,
        content_length: Any = "auto",
        fail_after: int | None = None,
        url: str = "https://huggingface.co/x",
    ) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = email.message.Message()
        # 長さ不明（content_length=None）の応答は chunked として扱う（http.client と同じ属性を持つ）
        self.chunked = content_length is None
        if content_length == "auto":
            self.headers["Content-Length"] = str(len(body))
        elif content_length is not None:
            self.headers["Content-Length"] = str(content_length)
        else:
            self.headers["Transfer-Encoding"] = "chunked"
        self._fail_after = fail_after
        self.returned = 0
        self._url = url

    def geturl(self) -> str:
        return self._url

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            raise AssertionError("unbounded read")
        if self._fail_after is not None and self.returned >= self._fail_after:
            raise TimeoutError("SECRET-in-exception")
        data = self._buf.read(n)
        self.returned += len(data)
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, factory):
        self.factory = factory  # url -> FakeResponse | Exception
        self.urls: list[str] = []

    def open(self, req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else req
        self.urls.append(url)
        result = self.factory(url)
        if isinstance(result, BaseException):
            raise result
        return result


class ForbiddenOpener:
    def open(self, req, timeout=None):
        raise AssertionError("network opener must not be used")


def serve_manifest(manifest: dict[str, Any], **resp_kw: Any):
    """resolve URL → manifest のファイル内容を返すファクトリ."""
    sizes = {f["path"]: f["size"] for f in manifest["files"]}

    def factory(url: str):
        path = url.split(f"/resolve/{manifest['dataset']['revision']}/", 1)[1]
        return FakeResponse(content_for(path, sizes[path]), **resp_kw)

    return factory


__all__ = ["make_event", "write_shard"]


# ---------------------------------------------------------------- 標準 HTTPResponse（R1）


class RawSocket:
    """http.client.HTTPResponse に生のバイト列を渡す偽ソケット（接続しない）."""

    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self._raw)


def http_response(head: str, body: bytes = b"", status: str = "200 OK"):
    import http.client

    raw = (f"HTTP/1.1 {status}\r\n" + head + "\r\n").encode("latin-1") + body
    resp = http.client.HTTPResponse(RawSocket(raw), method="GET")
    resp.begin()
    return resp


def chunked(*parts: bytes, terminate: bool = True) -> bytes:
    out = b"".join(f"{len(p):x}\r\n".encode() + p + b"\r\n" for p in parts)
    return out + (b"0\r\n\r\n" if terminate else b"")


class RecordingResponse:
    """標準 HTTPResponse を包み、read の要求サイズを記録する（境界のみのラッパー）."""

    def __init__(self, inner, url: str = "https://huggingface.co/x") -> None:
        self._inner = inner
        self.requests: list[int] = []
        self.url = url

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def geturl(self) -> str:
        return self.url

    def read(self, n=None):
        if n is None or n <= 0:
            raise AssertionError("unbounded or non-positive read")
        self.requests.append(n)
        return self._inner.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        close = getattr(self._inner, "close", None)
        if close is not None:
            close()
        return False


def fake_https_opener(routes, handler_cls):
    """実際の urllib.request.OpenerDirector に、通信しない https_open ハンドラーを組み込む.

    routes: url -> (status_line, head, body)。応答は標準 HTTPResponse で作り、リダイレクト処理・
    エラー処理は urllib の実装（と handler_cls）をそのまま通す。
    """
    import urllib.request

    class FakeHTTPS(urllib.request.BaseHandler):
        handler_order = 100

        def __init__(self) -> None:
            self.urls: list[str] = []
            self.reads: list[str] = []

        def https_open(self, req):
            url = req.full_url
            self.urls.append(url)
            if url not in routes:
                raise AssertionError("unexpected URL requested")
            status, head, body = routes[url]
            resp = http_response(head, body, status)
            original = resp.read
            fake = self

            def tracked(*a, **k):
                fake.reads.append(url)
                return original(*a, **k)

            resp.read = tracked
            resp.url = url
            resp.msg = resp.reason
            return resp

    fake = FakeHTTPS()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), handler_cls, fake)
    return opener, fake
