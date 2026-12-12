"""ML-00-D1-R1: 取得経路・予算・HTTP・保存先の回帰テスト（Codex の独立再現ケースを直接検出する）.

通信はすべて遮断し、ネットワーク境界（opener / https_open）とファイルシステム境界のみを差し替える。
"""

from __future__ import annotations

import copy
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import unittest
from unittest import mock

from src.data_pipeline import config as cfg_mod
from src.data_pipeline import download as dl
from src.data_pipeline import fsutil
from src.data_pipeline import manifest as mf

from .helpers import (
    RAW_CONFIG,
    FakeOpener,
    FakeResponse,
    ForbiddenOpener,
    RecordingResponse,
    TempDirTestCase,
    approval_for,
    block_network,
    chunked,
    content_for,
    fake_https_opener,
    http_response,
    make_manifest,
    serve_manifest,
    tree_entries,
    unblock_network,
)

REV = RAW_CONFIG["dataset"]["revision"]
TREE = f"https://huggingface.co/api/datasets/mercari-us/merrec/tree/{REV}/20230501"
RESOLVE = f"https://huggingface.co/datasets/mercari-us/merrec/resolve/{REV}"
SECRET = "SECRET-TOKEN-7f3a"


def setUpModule():  # noqa: N802
    block_network()


def tearDownModule():  # noqa: N802
    unblock_network()


def page(entries, link=None):
    resp = FakeResponse(json.dumps(entries).encode())
    if link is not None:
        resp.headers["Link"] = link
    return resp


# ---------------------------------------------------------------- R1-01 メタデータ取得経路


class MetadataPathTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.cfg = self.config()

    def tree(self, routes):
        opener = FakeOpener(lambda url: routes[url] if url in routes else AssertionError(url))
        return opener, lambda: mf.fetch_month_tree(self.cfg, "20230501", opener)

    def assert_rejected_before_request(self, next_url):
        opener, run = self.tree(
            {TREE: page(tree_entries("20230501", 2), f'<{next_url}>; rel="next"')}
        )
        with self.assertRaises(mf.MetadataError) as cm:
            run()
        self.assertEqual(cm.exception.code, "E_PAGINATION")
        self.assertEqual(opener.urls, [TREE])  # 遷移先には通信しない

    def test_next_page_to_parquet_resolve_url_is_rejected(self):
        # Codex 再現: 同一ホスト huggingface.co の resolve URL（Parquet 本文）
        self.assert_rejected_before_request(f"{RESOLVE}/20230501/000000000140.parquet")

    def test_other_repo_revision_month_and_apis_are_rejected(self):
        for url in (
            TREE.replace("mercari-us/merrec", "other/repo") + "?cursor=a",
            TREE.replace(REV, "0" * 40) + "?cursor=a",
            TREE.replace("20230501", "20230601") + "?cursor=a",
            TREE.replace("/datasets/", "/models/") + "?cursor=a",
            "https://datasets-server.huggingface.co/rows?dataset=mercari-us/merrec&offset=0",
            "https://huggingface.co/api/datasets/mercari-us/merrec/parquet?cursor=a",
            TREE + "/?cursor=a",
            TREE.replace("20230501", "%32%30%32%33%30%35%30%31") + "?cursor=a",
            TREE.replace("/tree/", "/tree/../resolve/") + "?cursor=a",
            "../../resolve/" + REV + "/20230501/000000000140.parquet",
            TREE + "?cursor=a&cursor=b",
            TREE + "?cursor=a&recursive=true",
            TREE + "?expand=true",
            TREE + "?cursor=a#frag",
            TREE + "?cursor=%0Aa",
            TREE.replace("https://", "https://user:pw@") + "?cursor=a",
            TREE.replace("huggingface.co", "huggingface.co:8443") + "?cursor=a",
            TREE.replace("huggingface.co", "huggingface.co:abc") + "?cursor=a",
            TREE.replace("https://", "http://") + "?cursor=a",
        ):
            with self.subTest(url=url):
                self.assert_rejected_before_request(url)

    def test_valid_relative_pagination_is_followed(self):
        nxt = TREE + "?cursor=Q1VSU09S&expand=false"
        routes = {
            TREE: page(tree_entries("20230501", 2), '<?cursor=Q1VSU09S&expand=false>; rel="next"'),
            nxt: page(tree_entries("20230501", 4)[2:]),
        }
        opener, run = self.tree(routes)
        self.assertEqual(len(run()), 4)
        self.assertEqual(opener.urls, [TREE, nxt])

    def test_cyclic_pagination_stops(self):
        a, b = TREE + "?cursor=A", TREE + "?cursor=B"
        routes = {
            TREE: page([], f'<{a}>; rel="next"'),
            a: page([], f'<{b}>; rel="next"'),
            b: page([], f'<{a}>; rel="next"'),
        }
        opener, run = self.tree(routes)
        with self.assertRaises(mf.MetadataError) as cm:
            run()
        self.assertEqual(cm.exception.code, "E_PAGINATION")
        self.assertEqual(opener.urls, [TREE, a, b])

    def test_page_limit_and_ambiguous_next(self):
        routes = {TREE: page([], f'<{TREE}?cursor=0>; rel="next"')}
        for i in range(10):
            routes[f"{TREE}?cursor={i}"] = page([], f'<{TREE}?cursor={i + 1}>; rel="next"')
        _, run = self.tree(routes)
        with self.assertRaises(mf.MetadataError) as cm:
            run()
        self.assertEqual(cm.exception.code, "E_PAGINATION")
        two = f'<{TREE}?cursor=a>; rel="next", <{TREE}?cursor=b>; rel="next"'
        _, run = self.tree({TREE: page([], two)})
        with self.assertRaises(mf.MetadataError):
            run()

    def test_cumulative_metadata_budget(self):
        body = json.dumps(tree_entries("20230501", 3)).encode()
        budget = mf.MetadataBudget(max_bytes=len(body) + 10, max_requests=5)
        routes = {
            TREE: page(tree_entries("20230501", 3), f'<{TREE}?cursor=a>; rel="next"'),
            f"{TREE}?cursor=a": page(tree_entries("20230501", 3)),
        }
        opener = FakeOpener(lambda url: routes[url])
        with self.assertRaises(mf.MetadataError) as cm:
            mf.fetch_month_tree(self.cfg, "20230501", opener, budget)
        self.assertEqual(cm.exception.code, "E_BUDGET")

    def test_metadata_redirect_is_not_followed_and_body_not_read(self):
        target = f"{RESOLVE}/20230501/000000000140.parquet"
        routes = {
            TREE: ("302 Found", f"Location: {target}\r\nContent-Length: 9000000\r\n", b"x" * 1000),
            target: ("200 OK", "Content-Length: 2\r\n", b"[]"),
        }
        opener, fake = fake_https_opener(routes, mf._RejectRedirect)
        with self.assertRaises(mf.MetadataError) as cm:
            mf.fetch_month_tree(self.cfg, "20230501", opener)
        self.assertEqual(cm.exception.code, "E_REDIRECT")
        self.assertEqual(fake.urls, [TREE])
        self.assertEqual(fake.reads, [])  # リダイレクト応答の本文を読まない

    def test_metadata_opener_uses_redirect_rejecting_handler(self):
        opener = mf.metadata_opener()
        self.assertTrue(any(isinstance(h, mf._RejectRedirect) for h in opener.handlers))


class MetadataHttpTests(TempDirTestCase):
    URL = "https://huggingface.co/api/x"

    def fetch(self, resp, cap=1000):
        return mf.fetch_json(FakeOpener(lambda url: resp), self.URL, cap, 5)

    def assert_code(self, resp, code):
        with self.assertRaises(mf.MetadataError) as cm:
            self.fetch(resp)
        self.assertEqual(cm.exception.code, code)

    def test_standard_response_framing_anomalies(self):
        cases = {
            "Content-Length: 2\r\nContent-Length: 3\r\n": b"[]",
            "Content-Length: 2, 3\r\n": b"[]",
            "Content-Length: +2\r\n": b"[]",
            "Content-Length: 2\r\nTransfer-Encoding: chunked\r\n": chunked(b"[]"),
            "Transfer-Encoding: chunked \r\n": chunked(b"[]"),
            "Transfer-Encoding: chunked\t\r\n": chunked(b"[]"),
            "Transfer-Encoding: gzip, chunked\r\n": chunked(b"[]"),
            "Connection: close\r\n": b"[]",
        }
        for head, body in cases.items():
            with self.subTest(head=head):
                self.assert_code(http_response(head, body), "E_LENGTH")
        self.assert_code(
            http_response("Content-Length: 2\r\nContent-Encoding: gzip\r\n", b"[]"), "E_ENCODING"
        )
        self.assert_code(
            http_response("Transfer-Encoding: chunked\r\n", chunked(b"[1,", terminate=False)),
            "E_LENGTH",
        )
        self.assertEqual(self.fetch(http_response("Content-Length: 2, 2\r\n", b"[]"))[0], [])
        self.assertEqual(
            self.fetch(http_response("Transfer-Encoding: chunked\r\n", chunked(b"[1,", b"2]")))[0],
            [1, 2],
        )

    def test_parser_state_mismatch_is_rejected(self):
        resp = FakeResponse(b"[]")
        resp.chunked = True  # ヘッダーは Content-Length だがパーサーは chunked
        self.assert_code(resp, "E_LENGTH")

    def test_bad_status_line_and_parse_errors_are_classified(self):
        for exc, code in (
            (http.client.BadStatusLine(SECRET), "E_PROTOCOL"),
            (http.client.LineTooLong(SECRET), "E_PROTOCOL"),
            (ValueError(SECRET), "E_PROTOCOL"),
        ):
            with self.subTest(exc=type(exc).__name__):
                with self.assertRaises(mf.MetadataError) as cm:
                    mf.fetch_json(FakeOpener(lambda url, e=exc: e), self.URL, 1000, 5)
                self.assertEqual(cm.exception.code, code)
                self.assertNotIn(SECRET, str(cm.exception))
        self.assert_code(FakeResponse(b"{bad json"), "E_JSON")
        self.assert_code(FakeResponse(b"[Infinity]"), "E_JSON")


# ---------------------------------------------------------------- 取得の共通準備


class AcqCase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.cfg = self.config()
        self.manifest = make_manifest(self.cfg)
        self.approval = approval_for(self.cfg, self.manifest)
        self.f0 = self.manifest["files"][0]

    def run_acquire(self, opener, **kw):
        return dl.acquire(self.cfg, self.manifest, self.approval, execute=True, opener=opener, **kw)

    def record(self):
        return json.loads((self.cfg.revision_raw_dir / dl.RECORD_NAME).read_text())

    def target(self, i=0):
        return dl.local_path_for(self.cfg.revision_raw_dir, self.manifest["files"][i]["path"])

    def body(self, i=0):
        f = self.manifest["files"][i]
        return content_for(f["path"], f["size"])

    def expect(self, code, opener, **kw):
        with self.assertRaises(dl.DownloadError) as cm:
            self.run_acquire(opener, **kw)
        self.assertEqual(cm.exception.code, code)
        return cm.exception


# ---------------------------------------------------------------- R1-03 / R1-05 本文の読み取り


class DownloadBodyTests(AcqCase):
    def first_only(self, make):
        calls = []

        def factory(url):
            calls.append(url)
            if len(calls) > 1:
                raise AssertionError("subsequent file must not be requested")
            return make()

        return FakeOpener(factory)

    def test_standard_response_framing_anomalies(self):
        body = self.body()
        n = len(body)
        cases = {
            f"Content-Length: {n}\r\nContent-Length: {n + 1}\r\n": ("D_FRAMING", body),
            f"Content-Length: {n}, {n + 1}\r\n": ("D_FRAMING", body),
            f"Content-Length: {n}\r\nTransfer-Encoding: chunked\r\n": ("D_FRAMING", chunked(body)),
            "Transfer-Encoding: chunked \r\n": ("D_FRAMING", chunked(body)),
            "Transfer-Encoding: chunked\t\r\n": ("D_FRAMING", chunked(body)),
            "Transfer-Encoding: identity\r\n": ("D_FRAMING", body),
            "Connection: close\r\n": ("D_FRAMING", body),
            f"Content-Length: {n}\r\nContent-Encoding: gzip\r\n": ("D_ENCODING", body),
            f"Content-Length: {n - 1}\r\n": ("D_LENGTH_HEADER", body),
        }
        for head, (code, raw) in cases.items():
            with self.subTest(head=head):
                self.tearDown()
                self.setUp()
                err = self.expect(code, self.first_only(lambda h=head, r=raw: http_response(h, r)))
                self.assertEqual(self.record()["bytes_received"], 0)  # 本文を読む前に拒否
                self.assertFalse(self.target().exists())
                self.assertIsNone(err.status)

    def test_chunked_cut_mid_chunk_counts_incomplete_read_partial(self):
        # 1 チャンク目（30 バイト）は完結、2 チャンク目は途中で切断。read(64) の 1 回の呼び出しで
        # http.client はアプリに 1 チャンク目だけを IncompleteRead.partial として渡す（切断された
        # チャンクの途中バイトはアプリに渡されないため計上しない）。
        body = self.body()
        raw = b"1e\r\n" + body[:30] + b"\r\n" + f"{len(body) - 30:x}\r\n".encode() + body[30:40]
        resp = RecordingResponse(http_response("Transfer-Encoding: chunked\r\n", raw))
        self.expect("D_TRUNCATED", self.first_only(lambda: resp))
        rec = self.record()
        self.assertEqual(rec["bytes_received"], 30)  # IncompleteRead.partial を加算
        self.assertEqual(rec["files"][0]["status"], "failed")
        self.assertFalse(list(self.cfg.revision_raw_dir.rglob("*.part")))

    def test_incomplete_read_partial_is_not_double_counted(self):
        class Partial(FakeResponse):
            def read(self, n=-1):
                if self.returned >= 64:
                    raise http.client.IncompleteRead(b"x" * 7)
                return super().read(n)

        self.expect(
            "D_TRUNCATED", self.first_only(lambda: Partial(self.body(), content_length=None))
        )
        self.assertEqual(self.record()["bytes_received"], 64 + 7)

    def test_chunked_success_and_trailing_data(self):
        ok = RecordingResponse(
            http_response("Transfer-Encoding: chunked\r\n", chunked(self.body()))
        )
        cfg = self.config(acquisition={"budget_bytes": 10_000})
        result = dl.acquire(
            cfg,
            self.manifest,
            self.approval,
            execute=True,
            opener=FakeOpener(
                lambda url: ok
                if url.endswith(self.f0["path"])
                else FakeResponse(
                    content_for(
                        url.rsplit(f"/{REV}/", 1)[1],
                        {f["path"]: f["size"] for f in self.manifest["files"]}[
                            url.rsplit(f"/{REV}/", 1)[1]
                        ],
                    )
                )
            ),
        )
        self.assertEqual(result.files[0].status, "downloaded")
        self.assertTrue(all(0 < n <= self.cfg.chunk_bytes for n in ok.requests))
        self.assertEqual(ok.requests[-1], 1)  # 終端確認の 1 バイトのみ

    def test_chunked_extra_body_is_oversize(self):
        extra = RecordingResponse(
            http_response("Transfer-Encoding: chunked\r\n", chunked(self.body(), b"EXTRA"))
        )
        self.expect("D_OVERSIZE", self.first_only(lambda: extra))
        self.assertEqual(self.record()["bytes_received"], self.f0["size"] + 1)

    def test_remaining_budget_equal_to_size_never_reads_extra_byte(self):
        # 残予算 = 期待サイズ: chunked は終端確認の 1 バイトを確保できないため読まずに拒否
        self.cfg = self.config(acquisition={"budget_bytes": self.manifest["total_bytes"]})
        self.approval = approval_for(self.cfg, self.manifest)
        self.manifest = make_manifest(self.cfg)
        self.approval = approval_for(self.cfg, self.manifest)
        resp = RecordingResponse(
            http_response("Transfer-Encoding: chunked\r\n", chunked(self.body(), b"OVER"))
        )
        # 最後のファイルだけが「残予算 = 期待サイズ」になるよう、それ以外は既存として置く
        last = len(self.manifest["files"]) - 1
        serve = serve_manifest(self.manifest)

        def factory(url):
            if url.endswith(self.manifest["files"][last]["path"]):
                return resp
            return serve(url)

        self.expect("D_BUDGET", FakeOpener(factory))
        self.assertEqual(resp.requests, [])
        rec = self.record()
        self.assertEqual(
            rec["cumulative_bytes_received"],
            self.manifest["total_bytes"] - self.manifest["files"][last]["size"],
        )
        self.assertLessEqual(rec["cumulative_bytes_received"], self.cfg.budget_bytes)

    def test_length_framed_overrun_is_not_read_beyond_budget(self):
        # Content-Length で終端が決まる応答は、余分な本文が送られても追加の read をしない
        self.cfg = self.config(acquisition={"budget_bytes": self.manifest["total_bytes"]})
        self.manifest = make_manifest(self.cfg)
        self.approval = approval_for(self.cfg, self.manifest)
        sizes = {f["path"]: f["size"] for f in self.manifest["files"]}
        recorded = []

        def factory(url):
            path = url.rsplit(f"/{REV}/", 1)[1]
            body = content_for(path, sizes[path])
            r = RecordingResponse(http_response(f"Content-Length: {len(body)}\r\n", body + b"OVER"))
            recorded.append(r)
            return r

        result = self.run_acquire(FakeOpener(factory))
        self.assertEqual(result.bytes_received, self.cfg.budget_bytes)
        for r, f in zip(recorded, self.manifest["files"], strict=True):
            self.assertEqual(sum(r.requests), f["size"])

    def test_bad_status_line_and_disconnect_are_classified(self):
        for exc, code in (
            (http.client.BadStatusLine(SECRET), "D_PROTOCOL"),
            (http.client.RemoteDisconnected(SECRET), "D_NETWORK"),
            (socket.timeout(SECRET), "D_TIMEOUT"),
        ):
            with self.subTest(exc=type(exc).__name__):
                self.tearDown()
                self.setUp()
                err = self.expect(code, FakeOpener(lambda url, e=exc: e))
                self.assertNotIn(SECRET, repr(err) + json.dumps(self.record()))


# ---------------------------------------------------------------- R1-04 リダイレクト


class RedirectTests(AcqCase):
    def opener_with(self, routes):
        sizes = {f["path"]: f["size"] for f in self.manifest["files"]}
        for f in self.manifest["files"][1:]:
            body = content_for(f["path"], sizes[f["path"]])
            routes.setdefault(
                f"{RESOLVE}/{f['path']}", ("200 OK", f"Content-Length: {len(body)}\r\n", body)
            )
        return fake_https_opener(routes, dl._AllowlistRedirect)

    def first(self):
        return f"{RESOLVE}/{self.f0['path']}"

    def ok(self):
        b = self.body()
        return ("200 OK", f"Content-Length: {len(b)}\r\n", b)

    def redirect(self, location, size=10_000_000):
        return ("302 Found", f"Location: {location}\r\nContent-Length: {size}\r\n", b"R" * 2048)

    def test_redirect_body_is_not_read_and_signed_url_not_recorded(self):
        signed = f"https://cas-bridge.xethub.hf.co/x?X-Amz-Signature={SECRET}"
        opener, fake = self.opener_with({self.first(): self.redirect(signed), signed: self.ok()})
        result = self.run_acquire(opener)
        self.assertEqual(result.files[0].status, "downloaded")
        self.assertNotIn(self.first(), fake.reads)  # 3xx 応答の本文は read しない
        self.assertNotIn(SECRET, json.dumps(self.record()))
        self.assertNotIn(SECRET, json.dumps([f.__dict__ for f in result.files]))

    def test_three_redirects_allowed_fourth_rejected(self):
        hops = [f"https://cdn-lfs.hf.co/h{i}" for i in range(4)]
        routes = {self.first(): self.redirect(hops[0])}
        for a, b in zip(hops, hops[1:], strict=False):
            routes[a] = self.redirect(b)
        routes[hops[2]] = self.ok()
        opener, fake = self.opener_with(dict(routes))
        self.run_acquire(opener)  # 3 回までは追従する
        self.tearDown()
        self.setUp()
        routes[hops[2]] = self.redirect(hops[3])
        routes[hops[3]] = self.ok()
        opener, fake = self.opener_with(routes)
        self.expect("D_REDIRECT", opener)
        self.assertNotIn(hops[3], fake.urls)
        self.assertEqual(fake.reads, [])

    def test_redirect_loops_and_disallowed_targets(self):
        a, b = "https://cdn-lfs.hf.co/a", "https://cdn-lfs.hf.co/b"
        targets = {
            "self-loop": {self.first(): self.redirect(self.first())},
            "two-url-loop": {
                self.first(): self.redirect(a),
                a: self.redirect(b),
                b: self.redirect(a),
            },
            "http-downgrade": {self.first(): self.redirect("http://cdn-lfs.hf.co/x")},
            "foreign-host": {self.first(): self.redirect("https://evil.example/x")},
            "lookalike": {self.first(): self.redirect("https://hf.co.evil.io/x")},
            "port": {self.first(): self.redirect("https://cdn-lfs.hf.co:8443/x")},
            "credentials": {self.first(): self.redirect("https://u:p@cdn-lfs.hf.co/x")},
            "no-location": {self.first(): ("302 Found", "Content-Length: 0\r\n", b"")},
        }
        for name, routes in targets.items():
            with self.subTest(name=name):
                self.tearDown()
                self.setUp()
                opener, fake = self.opener_with(routes)
                self.expect("D_REDIRECT", opener)
                self.assertEqual(fake.reads, [])
                self.assertFalse(self.target().exists())

    def test_download_opener_disables_automatic_redirects(self):
        opener = dl.download_opener()
        handlers = [
            h for h in opener.handlers if isinstance(h, dl.urllib.request.HTTPRedirectHandler)
        ]
        self.assertEqual(len(handlers), 1)
        self.assertIsInstance(handlers[0], dl._AllowlistRedirect)


# ---------------------------------------------------------------- R1-02 排他制御と累積予算


class ConcurrencyTests(AcqCase):
    def test_stale_plan_before_lock_does_not_double_spend(self):
        """Codex 再現: 2 処理が同じ未取得計画を持ち、合計で予算を二重使用する問題."""
        self.cfg = self.config(acquisition={"budget_bytes": self.manifest["total_bytes"]})
        self.manifest = make_manifest(self.cfg)
        self.approval = approval_for(self.cfg, self.manifest)
        opener_a = FakeOpener(serve_manifest(self.manifest))
        opener_b = FakeOpener(serve_manifest(self.manifest))
        b_planned = threading.Event()
        a_done = threading.Event()
        real_lock = dl._acquire_lock
        outcome = {}

        def gated_lock(cfg):
            if threading.current_thread().name == "proc-b":
                b_planned.set()  # B はロック前の計画（全件未取得）を作り終えた
                a_done.wait(10)
            return real_lock(cfg)

        def run_b():
            try:
                outcome["b"] = self.run_acquire(opener_b)
            except dl.DownloadError as e:
                outcome["b"] = e

        with mock.patch.object(dl, "_acquire_lock", gated_lock):
            t = threading.Thread(target=run_b, name="proc-b")
            t.start()
            self.assertTrue(b_planned.wait(10))
            outcome["a"] = self.run_acquire(opener_a)
            a_done.set()
            t.join(10)
        self.assertEqual(len(opener_a.urls), 12)
        self.assertEqual(opener_b.urls, [])  # B はロック後に再計算し、何も取得しない
        self.assertTrue(all(f.status == "already_present" for f in outcome["b"].files))
        rec = self.record()
        self.assertEqual(rec["cumulative_bytes_received"], self.manifest["total_bytes"])
        self.assertLessEqual(rec["cumulative_bytes_received"], self.cfg.budget_bytes)

    def test_concurrent_run_is_locked_out_while_transfer_in_progress(self):
        started, release = threading.Event(), threading.Event()
        serve = serve_manifest(self.manifest)

        def slow(url):
            started.set()
            release.wait(10)
            return serve(url)

        result = {}
        t = threading.Thread(target=lambda: result.update(a=self.run_acquire(FakeOpener(slow))))
        t.start()
        self.assertTrue(started.wait(10))
        try:
            self.expect("D_LOCKED", ForbiddenOpener())
            rec = self.record()  # A の予約が永続化されている
            self.assertEqual(rec["reservation"]["path"], self.f0["path"])
        finally:
            release.set()
            t.join(10)
        self.assertEqual(self.record()["cumulative_bytes_received"], self.manifest["total_bytes"])

    def test_recheck_after_lock_uses_fresh_manifest_and_approval(self):
        changed = copy.deepcopy(self.manifest)
        changed["files"][0]["lfs_sha256"] = "e" * 64
        self.expect("D_STALE_PLAN", ForbiddenOpener(), reload=lambda: (changed, self.approval))
        revoked = dict(self.approval, status="not_approved")
        self.expect("D_GATE", ForbiddenOpener(), reload=lambda: (self.manifest, revoked))
        self.assertFalse((self.cfg.revision_raw_dir / dl.LOCK_NAME).exists())

    def test_budget_recomputed_after_lock_from_record(self):
        self.run_acquire(FakeOpener(serve_manifest(self.manifest)))
        self.target(0).unlink()  # 利用者が削除 → 再取得は累積予算に再計上される
        cfg = self.cfg
        rec = self.record()
        used = cfg.budget_bytes - self.f0["size"] + 1
        rec["runs"][-1].update(bytes_consumed=used, cumulative_after=used)
        rec["cumulative_bytes_received"] = rec["bytes_received"] = used
        (cfg.revision_raw_dir / dl.RECORD_NAME).write_text(json.dumps(rec))
        self.expect("D_BUDGET", ForbiddenOpener())


# ---------------------------------------------------------------- R1-06 取得記録・異常終了


class RecordTests(AcqCase):
    def done(self):
        self.run_acquire(FakeOpener(serve_manifest(self.manifest)))
        return self.record()

    def write(self, rec):
        (self.cfg.revision_raw_dir / dl.RECORD_NAME).write_text(json.dumps(rec))

    def test_semantically_inconsistent_records_are_rejected(self):
        base = self.done()
        total = self.manifest["total_bytes"]
        mutations = {
            "cumulative-not-sum-of-runs": lambda r: r.update(cumulative_bytes_received=total + 5),
            "decreasing": lambda r: r["runs"][-1].update(cumulative_after=1, bytes_consumed=1)
            or r.update(cumulative_bytes_received=1, bytes_received=1),
            "verified-exceeds-cumulative": lambda r: (
                r["runs"][-1].update(bytes_consumed=10, cumulative_after=10),
                r.update(cumulative_bytes_received=10, bytes_received=10),
            ),
            "bool-amount": lambda r: r.update(cumulative_bytes_received=True),
            "negative": lambda r: r["runs"][-1].update(bytes_consumed=-1),
            "wrong-hash": lambda r: r["files"][0].update(sha256="0" * 64),
            "other-budget": lambda r: r.update(budget_bytes=1),
            "other-revision": lambda r: r.update(revision="0" * 40),
            "missing-files": lambda r: r.update(files=r["files"][:-1]),
            "orphan-reservation": lambda r: r.update(
                reservation={"path": self.f0["path"], "reserved_bytes": 1, "run_id": "x"}
            ),
            "version": lambda r: r.update(record_version=1),
            "bad-time": lambda r: r.update(recorded_at_utc="yesterday"),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                rec = copy.deepcopy(base)
                mutate(rec)
                self.write(rec)
                self.expect("D_RECORD", ForbiddenOpener())
                with self.assertRaises(dl.DownloadError):
                    dl.verified_local_files(self.cfg, self.manifest)
        (self.cfg.revision_raw_dir / dl.RECORD_NAME).write_text("{not json")
        self.expect("D_RECORD", ForbiddenOpener())

    def test_missing_record_with_existing_files_stops(self):
        self.done()
        (self.cfg.revision_raw_dir / dl.RECORD_NAME).unlink()
        self.expect("D_RECORD_MISSING", ForbiddenOpener())
        with self.assertRaises(dl.DownloadError) as cm:
            dl.verified_local_files(self.cfg, self.manifest)
        self.assertEqual(cm.exception.code, "D_MISSING")

    def test_missing_record_with_part_file_stops(self):
        part = self.target().with_name(self.target().name + ".part")
        part.parent.mkdir(parents=True)
        part.write_bytes(b"partial")
        self.expect("D_RECORD_MISSING", ForbiddenOpener())
        self.assertTrue(part.exists())  # 手動確認のため削除しない

    def test_existing_file_not_in_record_stops(self):
        self.done()
        rec = self.record()
        rec["files"][3].update(status="pending", sha256=None)
        self.write(rec)
        self.expect("D_RECORD_MISMATCH", ForbiddenOpener())

    def test_reservation_is_persisted_before_network(self):
        seen = {}
        serve = serve_manifest(self.manifest)

        def factory(url):
            if not seen:
                seen["rec"] = self.record()
            return serve(url)

        self.run_acquire(FakeOpener(factory))
        res = seen["rec"]["reservation"]
        self.assertEqual(res["path"], self.f0["path"])
        self.assertEqual(res["reserved_bytes"], self.f0["size"] + 1)
        self.assertEqual(seen["rec"]["runs"][-1]["outcome"], "running")
        self.assertIsNone(self.record()["reservation"])

    def test_record_write_failure_before_transfer_does_not_open_network(self):
        real = fsutil.atomic_write_json
        calls = {"n": 0}

        def failing(root, path, payload):
            calls["n"] += 1
            if calls["n"] == 2:  # 1 回目: 実行開始、2 回目: 予約
                raise OSError("SECRET disk full")
            return real(root, path, payload)

        with mock.patch.object(fsutil, "atomic_write_json", failing):
            self.expect("D_RECORD_WRITE", ForbiddenOpener())
        self.assertIsNone(self.record()["reservation"])

    def test_record_write_failure_after_transfer_keeps_reservation_and_recovers(self):
        real = fsutil.atomic_write_json
        calls = {"n": 0}

        def failing(root, path, payload):
            calls["n"] += 1
            if calls["n"] == 3:  # 1 ファイル目の精算
                raise OSError("disk full")
            return real(root, path, payload)

        with mock.patch.object(fsutil, "atomic_write_json", failing):
            self.expect("D_RECORD_WRITE", FakeOpener(serve_manifest(self.manifest)))
        rec = self.record()
        self.assertIsNotNone(rec["reservation"])  # 未精算の予約がディスクに残る
        self.expect("D_RESERVATION_PENDING", ForbiddenOpener())
        with self.assertRaises(dl.DownloadError):
            dl.verified_local_files(self.cfg, self.manifest)
        summary = dl.recover_aborted(self.cfg, self.manifest)
        self.assertEqual(summary["consumed_bytes"], self.f0["size"] + 1)  # 予約分を全額消費
        rec = self.record()
        self.assertEqual(rec["cumulative_bytes_received"], self.f0["size"] + 1)
        self.assertEqual(rec["files"][0]["status"], "verified")  # 置換済みファイルは検証して採用
        self.run_acquire(FakeOpener(serve_manifest(self.manifest)))
        self.assertEqual(
            self.record()["cumulative_bytes_received"], self.manifest["total_bytes"] + 1
        )

    def test_abnormal_termination_leaves_reservation_and_lock_recovery(self):
        def interrupted(url):
            raise KeyboardInterrupt  # プロセス中断（精算されない）

        with self.assertRaises(KeyboardInterrupt):
            self.run_acquire(FakeOpener(interrupted))
        self.assertIsNotNone(self.record()["reservation"])
        # SIGKILL 相当: 所有プロセスが存在しないロックファイルが残っている状態
        dead = subprocess.run(
            [sys.executable, "-c", "import os; print(os.getpid())"],
            capture_output=True,
            text=True,
            check=True,
        )
        lock = self.cfg.revision_raw_dir / dl.LOCK_NAME
        lock.write_text(
            json.dumps({"pid": int(dead.stdout), "host": socket.gethostname(), "token": "t"})
        )
        self.expect("D_LOCKED", ForbiddenOpener())
        summary = dl.recover_aborted(self.cfg, self.manifest)
        self.assertTrue(summary["recovered"])
        self.assertEqual(self.record()["cumulative_bytes_received"], self.f0["size"] + 1)
        self.assertFalse(lock.exists())

    def test_recover_refuses_live_or_unknown_lock_owner(self):
        lock = self.cfg.revision_raw_dir / dl.LOCK_NAME
        lock.parent.mkdir(parents=True)
        for content in (
            "",
            json.dumps({"pid": os.getpid(), "host": socket.gethostname(), "token": "t"}),
            json.dumps({"pid": 1, "host": "other-host", "token": "t"}),
        ):
            with self.subTest(content=content[:20]):
                lock.write_text(content)
                with self.assertRaises(dl.DownloadError) as cm:
                    dl.recover_aborted(self.cfg, self.manifest)
                self.assertEqual(cm.exception.code, "D_LOCKED")
                self.assertTrue(lock.exists())

    def test_unexpected_exception_consumes_reservation(self):
        def boom(url):
            raise RuntimeError(SECRET)

        err = self.expect("D_INTERNAL", FakeOpener(boom))
        self.assertNotIn(SECRET, str(err))
        rec = self.record()
        self.assertEqual(rec["cumulative_bytes_received"], self.f0["size"] + 1)
        self.assertIsNone(rec["reservation"])


# ---------------------------------------------------------------- R1-07 保存先


class PathSafetyTests(AcqCase):
    def outside(self):
        out = self.root / "outside"
        out.mkdir(exist_ok=True)
        return out

    def test_revision_directory_symlink_is_rejected(self):
        """Codex 再現: raw/<revision> 自体がシンボリックリンク."""
        raw = self.cfg.raw_dir
        raw.mkdir(parents=True)
        self.cfg.revision_raw_dir.symlink_to(self.outside(), target_is_directory=True)
        for call in (
            lambda: dl.acquire(
                self.cfg, self.manifest, self.approval, execute=True, opener=ForbiddenOpener()
            ),
            lambda: dl.plan_downloads(self.cfg, self.manifest),
            lambda: dl.verified_local_files(self.cfg, self.manifest),
            lambda: dl.recover_aborted(self.cfg, self.manifest),
        ):
            with self.assertRaises(dl.DownloadError) as cm:
                call()
            self.assertEqual(cm.exception.code, "D_PATH")
        self.assertEqual(list(self.outside().iterdir()), [])

    def test_raw_and_parent_symlinks_are_rejected_by_config(self):
        (self.root / "data").symlink_to(self.outside(), target_is_directory=True)
        with self.assertRaises(cfg_mod.ConfigError):
            self.config()

    def test_record_lock_and_part_symlinks_are_rejected(self):
        base = self.cfg.revision_raw_dir
        for name in (dl.RECORD_NAME, dl.LOCK_NAME):
            with self.subTest(name=name):
                base.mkdir(parents=True, exist_ok=True)
                link = base / name
                link.symlink_to(self.outside() / "victim")
                with self.assertRaises(dl.DownloadError) as cm:
                    self.run_acquire(ForbiddenOpener())
                self.assertIn(cm.exception.code, ("D_PATH", "D_LOCKED"))
                self.assertFalse((self.outside() / "victim").exists())
                link.unlink()
        month = self.target().parent
        month.mkdir(parents=True)
        (month / (self.target().name + ".part")).symlink_to(self.outside() / "victim")
        with self.assertRaises(dl.DownloadError) as cm:
            self.run_acquire(ForbiddenOpener())
        self.assertEqual(cm.exception.code, "D_PATH")
        self.assertFalse((self.outside() / "victim").exists())

    def test_existing_file_symlink_is_not_reused(self):
        month = self.target().parent
        month.mkdir(parents=True)
        real = self.outside() / "copy.parquet"
        real.write_bytes(self.body())
        self.target().symlink_to(real)
        with self.assertRaises(dl.DownloadError) as cm:
            dl.plan_downloads(self.cfg, self.manifest)
        self.assertEqual(cm.exception.code, "D_PATH")

    def test_month_directory_symlink_inside_allowed_area_is_rejected(self):
        base = self.cfg.revision_raw_dir
        (base / "elsewhere").mkdir(parents=True)
        (base / "20230501").symlink_to(base / "elsewhere", target_is_directory=True)
        with self.assertRaises(dl.DownloadError) as cm:
            dl.plan_downloads(self.cfg, self.manifest)
        self.assertEqual(cm.exception.code, "D_PATH")


# ---------------------------------------------------------------- R1-05 設定・P03・P04


class ConfigAndGateTests(TempDirTestCase):
    def test_read_limits_must_be_positive_ints(self):
        for key in ("chunk_bytes", "metadata_max_bytes"):
            for value in (0, -1, True, False, 1.5, "64", 10**12):
                raw = copy.deepcopy(RAW_CONFIG)
                raw["acquisition"][key] = value
                with self.subTest(key=key, value=value), self.assertRaises(cfg_mod.ConfigError):
                    cfg_mod.from_dict(raw, ml_root=self.root)

    def test_configured_chunk_limit_is_applied_to_reads(self):
        cfg = self.config(acquisition={"chunk_bytes": 17})
        m = make_manifest(cfg)
        responses = []
        serve = serve_manifest(m)

        def factory(url):
            r = RecordingResponse(serve(url))
            responses.append(r)
            return r

        dl.acquire(cfg, m, approval_for(cfg, m), execute=True, opener=FakeOpener(factory))
        self.assertTrue(all(0 < n <= 17 for r in responses for n in r.requests))

    def test_approved_at_must_be_valid_utc(self):
        cfg = self.config()
        m = make_manifest(cfg)
        for value in (
            "",
            "2026-12-12",
            "2026-12-12T00:00:00+09:00",
            "2026-02-30T00:00:00Z",
            "2026-12-12T25:00:00Z",
            "1999-01-01T00:00:00Z",
            "2999-01-01T00:00:00Z",
            5,
        ):
            with self.subTest(value=value):
                failures = mf.check_gate(cfg, m, approval_for(cfg, m, approved_at_utc=value))
                self.assertIn("G_APPROVED_AT", failures)

    def test_license_tag_change_invalidates_approval(self):
        cfg = self.config()
        m = make_manifest(cfg)
        approval = approval_for(cfg, m)
        self.assertEqual(mf.check_gate(cfg, m, approval), [])
        changed = copy.deepcopy(m)
        changed["dataset"]["license_tag"] = "cc-by-4.0"
        self.assertEqual(mf.selection_digest(changed), mf.selection_digest(m))  # ダイジェストは維持
        self.assertIn("G_LICENSE_TAG", mf.check_gate(cfg, changed, approval))
        with self.assertRaises(mf.ManifestError) as cm:
            mf.validate_manifest(changed, cfg)
        self.assertEqual(cm.exception.code, "M_LICENSE_MISMATCH")
        self.assertIn(
            "G_LICENSE_TAG", mf.check_gate(cfg, m, dict(approval, approved_license_tag=""))
        )

    def test_month_statistics_are_validated(self):
        cfg = self.config()
        for mutate in (
            lambda m: m["months"]["20230501"].update(selected_bytes=1),
            lambda m: m["months"]["20230601"].update(selected_shards=3),
            lambda m: m["months"]["20230701"].update(available_shards=1),
            lambda m: m["months"].pop("20231001"),
            lambda m: m["selection"].update(shards_per_month=3),
        ):
            m = make_manifest(cfg)
            mutate(m)
            with self.assertRaises(mf.ManifestError):
                mf.validate_manifest(m, cfg)

    def test_repository_manifest_digest_and_approval_unchanged(self):
        cfg = cfg_mod.load_config()
        m = mf.load_manifest(cfg.manifest_path)
        mf.validate_manifest(m, cfg)
        self.assertEqual(
            mf.selection_digest(m),
            "9e27562e094d1cf656da6316d2fb401aeaa6369cc4c094548fc1c21675dbe26c",
        )
        self.assertEqual(m["total_bytes"], 934_231_006)
        approval = mf.load_approval(cfg.approval_path)
        self.assertEqual(approval["status"], "not_approved")
        self.assertEqual(approval["license_review_status"], "unconfirmed")
        self.assertEqual(approval["approved_license_tag"], "")


if __name__ == "__main__":
    unittest.main()
