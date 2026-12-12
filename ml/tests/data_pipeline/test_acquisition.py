"""取得基盤（設定・manifest・承認ゲート・ファイル取得）の回帰テスト（通信はすべてモック）."""

from __future__ import annotations

import copy
import json
import os
import socket
import unittest
import urllib.error
import urllib.request
from unittest import mock

from src.data_pipeline import config as cfg_mod
from src.data_pipeline import download as dl
from src.data_pipeline import manifest as mf

from .helpers import (
    MONTHS,
    OTHER_REVISION,
    RAW_CONFIG,
    FakeOpener,
    FakeResponse,
    ForbiddenOpener,
    TempDirTestCase,
    approval_for,
    block_network,
    content_for,
    make_manifest,
    serve_manifest,
    tree_entries,
    unblock_network,
)


def setUpModule():  # noqa: N802
    block_network()


def tearDownModule():  # noqa: N802
    unblock_network()


class ConfigTests(TempDirTestCase):
    def test_revision_must_be_full_sha(self):
        for rev in ("", "main", "dd2b3c6", "DD2B3C6F6F19D4814BB839EE6E8AB41926A14343"):
            raw = copy.deepcopy(RAW_CONFIG)
            raw["dataset"]["revision"] = rev
            with self.subTest(rev=rev), self.assertRaises(cfg_mod.ConfigError):
                cfg_mod.from_dict(raw, ml_root=self.root)

    def test_revision_key_missing(self):
        raw = copy.deepcopy(RAW_CONFIG)
        del raw["dataset"]["revision"]
        with self.assertRaises(cfg_mod.ConfigError):
            cfg_mod.from_dict(raw, ml_root=self.root)

    def test_output_paths_cannot_escape(self):
        for key, value in (("raw_dir", "../outside"), ("raw_dir", "/tmp/x"), ("raw_dir", "src")):
            raw = copy.deepcopy(RAW_CONFIG)
            raw["acquisition"][key] = value
            with self.subTest(value=value), self.assertRaises(cfg_mod.ConfigError):
                cfg_mod.from_dict(raw, ml_root=self.root)

    def test_repository_config_loads_and_is_not_approved(self):
        cfg = cfg_mod.load_config()
        self.assertEqual(len(cfg.revision), 40)
        approval = mf.load_approval(cfg.approval_path)
        self.assertEqual(approval["status"], "not_approved")
        self.assertEqual(approval["license_review_status"], "unconfirmed")


class ManifestTests(TempDirTestCase):
    def test_selection_is_sorted_seeded_and_reproducible(self):
        shards, _ = mf.parse_month_entries("20230501", list(reversed(tree_entries("20230501", 9))))
        a = mf.select_shards(shards, "20230501", 2, 42)
        b = mf.select_shards(list(reversed(shards)), "20230501", 2, 42)
        self.assertEqual(a, b)  # 入力順に依存しない
        self.assertEqual([s["path"] for s in a], sorted(s["path"] for s in a))
        c = mf.select_shards(shards, "20230501", 2, 7)
        self.assertEqual(len(c), 2)

    def test_other_months_and_non_shard_entries_are_ignored(self):
        entries = tree_entries("20230501", 3, extra=True) + tree_entries("20230601", 1)
        shards, ignored = mf.parse_month_entries("20230501", entries)
        self.assertEqual(len(shards), 3)
        self.assertEqual(ignored, 3)
        self.assertTrue(all(s["path"].startswith("20230501/") for s in shards))

    def test_shortage_stops(self):
        cfg = self.config()
        entries = {m: tree_entries(m, 4) for m in cfg.months}
        entries["20230801"] = tree_entries("20230801", 1)
        with self.assertRaises(mf.MetadataError) as cm:
            mf.build_manifest(cfg, {}, entries, mf.dt.datetime.now(mf.dt.UTC))
        self.assertEqual(cm.exception.code, "E_SHORTAGE")

    def test_entry_with_bad_hash_is_rejected(self):
        entries = tree_entries("20230501", 2)
        entries[0]["lfs"]["oid"] = "abc"
        with self.assertRaises(mf.MetadataError):
            mf.parse_month_entries("20230501", entries)

    def test_manifest_counts_and_validation(self):
        cfg = self.config()
        m = make_manifest(cfg)
        mf.validate_manifest(m, cfg)
        self.assertEqual(len(m["files"]), 12)
        self.assertEqual(m["total_bytes"], sum(f["size"] for f in m["files"]))
        self.assertEqual(m["license_review"]["status"], "unconfirmed")
        self.assertEqual(sorted(m["months"]), MONTHS)

    def test_manifest_revision_missing_or_mismatched(self):
        cfg = self.config()
        m = make_manifest(cfg)
        bad = copy.deepcopy(m)
        bad["dataset"]["revision"] = "main"
        with self.assertRaises(mf.ManifestError) as cm:
            mf.validate_manifest(bad, cfg)
        self.assertEqual(cm.exception.code, "M_REVISION_MISSING")
        bad["dataset"]["revision"] = OTHER_REVISION
        with self.assertRaises(mf.ManifestError) as cm:
            mf.validate_manifest(bad, cfg)
        self.assertEqual(cm.exception.code, "M_REVISION_MISMATCH")

    def test_manifest_path_traversal_rejected(self):
        cfg = self.config()
        for path in ("../20230501/000000000000.parquet", "20230501/../../x.parquet", "/etc/x"):
            m = make_manifest(cfg)
            m["files"][0]["path"] = path
            with self.subTest(path=path), self.assertRaises(mf.ManifestError):
                mf.validate_manifest(m, cfg)

    def test_repository_manifest_is_consistent(self):
        cfg = cfg_mod.load_config()
        m = mf.load_manifest(cfg.manifest_path)
        mf.validate_manifest(m, cfg)
        self.assertEqual(m["dataset"]["revision"], cfg.revision)
        self.assertEqual(m["selection"]["seed"], 42)


class MetadataFetchTests(TempDirTestCase):
    def test_too_large_body_is_rejected_before_reading(self):
        opener = FakeOpener(lambda url: FakeResponse(b"[]", content_length=10**9))
        with self.assertRaises(mf.MetadataError) as cm:
            mf.fetch_json(opener, "https://huggingface.co/api/x", 1000, 5)
        self.assertEqual(cm.exception.code, "E_TOO_LARGE")

    def test_body_over_cap_without_length(self):
        opener = FakeOpener(
            lambda url: FakeResponse(b"[" + b" " * 2000 + b"]", content_length=None)
        )
        with self.assertRaises(mf.MetadataError) as cm:
            mf.fetch_json(opener, "https://huggingface.co/api/x", 1000, 5)
        self.assertEqual(cm.exception.code, "E_TOO_LARGE")

    def test_timeout_maps_to_code_without_message(self):
        opener = FakeOpener(lambda url: socket.timeout("SECRET"))
        with self.assertRaises(mf.MetadataError) as cm:
            mf.fetch_json(opener, "https://huggingface.co/api/x", 1000, 5)
        self.assertEqual(cm.exception.code, "E_TIMEOUT")
        self.assertNotIn("SECRET", str(cm.exception))

    def test_revision_mismatch_and_full_fetch(self):
        cfg = self.config()

        def factory(url):
            if "/revision/" in url:
                return FakeResponse(json.dumps({"sha": OTHER_REVISION}).encode())
            raise AssertionError("tree must not be fetched")

        with self.assertRaises(mf.MetadataError) as cm:
            mf.fetch_and_build_manifest(cfg, FakeOpener(factory))
        self.assertEqual(cm.exception.code, "E_REVISION")

        def good(url):
            if "/revision/" in url:
                body = {"sha": cfg.revision, "cardData": {"license": "cc-by-nc-4.0"}}
                return FakeResponse(json.dumps(body).encode())
            month = url.rsplit("/", 1)[1]
            return FakeResponse(json.dumps(tree_entries(month, 5)).encode())

        opener = FakeOpener(good)
        m = mf.fetch_and_build_manifest(cfg, opener)
        mf.validate_manifest(m, cfg)
        self.assertTrue(all(f"/{cfg.revision}" in u for u in opener.urls))
        self.assertEqual(m["dataset"]["license_tag"], "cc-by-nc-4.0")

    def test_pagination_to_foreign_host_is_rejected(self):
        resp = FakeResponse(b"[]")
        resp.headers["Link"] = '<https://evil.example/next>; rel="next"'
        with self.assertRaises(mf.MetadataError) as cm:
            mf._next_link(resp.headers)
        self.assertEqual(cm.exception.code, "E_PAGINATION")


class GateTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.cfg = self.config()
        self.manifest = make_manifest(self.cfg)

    def test_default_approval_file_blocks(self):
        approval = mf.load_approval(cfg_mod.load_config().approval_path)
        failures = mf.check_gate(self.cfg, self.manifest, approval)
        self.assertIn("G_NOT_APPROVED", failures)
        self.assertIn("G_LICENSE_UNCONFIRMED", failures)

    def test_full_approval_passes(self):
        self.assertEqual(
            mf.check_gate(self.cfg, self.manifest, approval_for(self.cfg, self.manifest)), []
        )

    def test_each_mismatch_blocks(self):
        cases = {
            "G_REVISION": {"approved_revision": OTHER_REVISION},
            "G_MANIFEST": {"approved_manifest_digest": "0" * 64},
            "G_BUDGET": {"approved_budget_bytes": self.cfg.budget_bytes + 1},
            "G_LICENSE_UNCONFIRMED": {"license_review_status": "confirmed"},
            "G_APPROVER": {"approval_reference": " "},
        }
        for code, over in cases.items():
            with self.subTest(code=code):
                approval = approval_for(self.cfg, self.manifest, **over)
                self.assertIn(code, mf.check_gate(self.cfg, self.manifest, approval))

    def test_changed_target_invalidates_digest(self):
        approval = approval_for(self.cfg, self.manifest)
        changed = copy.deepcopy(self.manifest)
        changed["files"][0]["size"] += 1
        self.assertIn("G_MANIFEST", mf.check_gate(self.cfg, changed, approval))

    def test_over_budget(self):
        cfg = self.config(acquisition={"budget_bytes": 100})
        m = make_manifest(cfg)
        self.assertIn("G_OVER_BUDGET", mf.check_gate(cfg, m, approval_for(cfg, m)))

    def test_environment_variables_do_not_approve(self):
        env = {"MERREC_APPROVED": "1", "LICENSE_CONFIRMED": "true", "HF_HUB_OFFLINE": "0"}
        with mock.patch.dict(os.environ, env):
            failures = mf.check_gate(self.cfg, self.manifest, None)
        self.assertEqual(failures, ["G_APPROVAL_FILE"])


class DownloadTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.cfg = self.config()
        self.manifest = make_manifest(self.cfg)
        self.approval = approval_for(self.cfg, self.manifest)

    def target(self, i=0):
        return dl.local_path_for(self.cfg.revision_raw_dir, self.manifest["files"][i]["path"])

    def test_dry_run_default_never_opens_network(self):
        result = dl.acquire(self.cfg, self.manifest, self.approval, opener=ForbiddenOpener())
        self.assertFalse(result.executed)
        self.assertTrue(all(f.status == "planned" for f in result.files))
        self.assertFalse(self.cfg.revision_raw_dir.exists())

    def test_unapproved_refuses_without_network(self):
        with self.assertRaises(dl.DownloadError) as cm:
            dl.acquire(self.cfg, self.manifest, None, execute=True, opener=ForbiddenOpener())
        self.assertEqual(cm.exception.code, "D_GATE")

    def test_manifest_mismatch_refuses(self):
        changed = copy.deepcopy(self.manifest)
        changed["files"][0]["lfs_sha256"] = "f" * 64
        with self.assertRaises(dl.DownloadError) as cm:
            dl.acquire(self.cfg, changed, self.approval, execute=True, opener=ForbiddenOpener())
        self.assertEqual(cm.exception.code, "D_GATE")

    def test_successful_download_and_rerun_skips(self):
        opener = FakeOpener(serve_manifest(self.manifest))
        result = dl.acquire(self.cfg, self.manifest, self.approval, execute=True, opener=opener)
        self.assertEqual(len(opener.urls), 12)
        self.assertTrue(all(f"/resolve/{self.cfg.revision}/" in u for u in opener.urls))
        self.assertEqual(result.bytes_received, self.manifest["total_bytes"])
        self.assertTrue(all(f.verified and f.status == "downloaded" for f in result.files))
        record = json.loads((self.cfg.revision_raw_dir / dl.RECORD_NAME).read_text())
        self.assertEqual(record["cumulative_bytes_received"], self.manifest["total_bytes"])
        self.assertFalse(list(self.cfg.revision_raw_dir.rglob("*.part")))
        self.assertFalse((self.cfg.revision_raw_dir / dl.LOCK_NAME).exists())
        again = dl.acquire(
            self.cfg, self.manifest, self.approval, execute=True, opener=ForbiddenOpener()
        )
        self.assertTrue(all(f.status == "already_present" for f in again.files))
        self.assertEqual(again.bytes_received, 0)
        self.assertEqual(len(dl.verified_local_files(self.cfg, self.manifest)), 12)

    def _fail(self, code, **resp_kw):
        opener = FakeOpener(serve_manifest(self.manifest, **resp_kw))
        with self.assertRaises(dl.DownloadError) as cm:
            dl.acquire(self.cfg, self.manifest, self.approval, execute=True, opener=opener)
        self.assertEqual(cm.exception.code, code)
        self.assertEqual(len(opener.urls), 1)  # 失敗後は次のファイルへ進まない（再試行しない）
        self.assertFalse(self.target().exists())
        self.assertFalse(list(self.cfg.revision_raw_dir.rglob("*.part")))
        record = json.loads((self.cfg.revision_raw_dir / dl.RECORD_NAME).read_text())
        self.assertEqual(record["files"][0]["status"], "failed")
        return record

    def test_content_length_mismatch(self):
        self._fail("D_LENGTH_HEADER", content_length=1)

    def test_truncated_body_is_rejected(self):
        size = self.manifest["files"][0]["size"]

        def factory(url):
            return FakeResponse(
                content_for(self.manifest["files"][0]["path"], size)[:-5], content_length=None
            )

        opener = FakeOpener(factory)
        with self.assertRaises(dl.DownloadError) as cm:
            dl.acquire(self.cfg, self.manifest, self.approval, execute=True, opener=opener)
        self.assertEqual(cm.exception.code, "D_TRUNCATED")
        self.assertFalse(self.target().exists())
        self.assertFalse(list(self.cfg.revision_raw_dir.rglob("*.part")))

    def test_disconnect_mid_stream(self):
        record = self._fail("D_TIMEOUT", fail_after=64)
        self.assertGreater(record["bytes_received"], 0)  # 受信済みの分は予算に計上

    def test_hash_mismatch(self):
        f0 = self.manifest["files"][0]

        def factory(url):
            return FakeResponse(b"x" * f0["size"])

        opener = FakeOpener(factory)
        with self.assertRaises(dl.DownloadError) as cm:
            dl.acquire(self.cfg, self.manifest, self.approval, execute=True, opener=opener)
        self.assertEqual(cm.exception.code, "D_HASH")
        self.assertFalse(self.target().exists())

    def test_oversize_body(self):
        f0 = self.manifest["files"][0]

        def factory(url):
            return FakeResponse(content_for(f0["path"], f0["size"]) + b"extra", content_length=None)

        opener = FakeOpener(factory)
        with self.assertRaises(dl.DownloadError) as cm:
            dl.acquire(self.cfg, self.manifest, self.approval, execute=True, opener=opener)
        self.assertEqual(cm.exception.code, "D_OVERSIZE")
        self.assertFalse(self.target().exists())

    def test_http_error_body_not_read(self):
        def factory(url):
            return urllib.error.HTTPError(url, 500, "SECRET", {}, None)

        opener = FakeOpener(factory)
        with self.assertRaises(dl.DownloadError) as cm:
            dl.acquire(self.cfg, self.manifest, self.approval, execute=True, opener=opener)
        self.assertEqual((cm.exception.code, cm.exception.status), ("D_HTTP", 500))

    def test_stale_partial_file_is_not_adopted(self):
        # R1-06: 取得記録がある状態（前回の失敗後）に残った途中ファイルは採用せず破棄する。
        # 記録がない状態の途中ファイルは test_missing_record_with_part_file_stops で停止を確認する。
        self._fail("D_TIMEOUT", fail_after=64)
        part = self.target().with_name(self.target().name + ".part")
        part.write_bytes(b"partial-garbage")
        plan = dl.plan_downloads(self.cfg, self.manifest)
        self.assertEqual(plan[0].status, "planned")
        with self.assertRaises(dl.DownloadError):
            dl.verified_local_files(self.cfg, self.manifest)
        dl.acquire(
            self.cfg,
            self.manifest,
            self.approval,
            execute=True,
            opener=FakeOpener(serve_manifest(self.manifest)),
        )
        self.assertFalse(part.exists())
        self.assertEqual(dl.sha256_file(self.target()), self.manifest["files"][0]["lfs_sha256"])

    def test_existing_corrupt_file_stops(self):
        self.target().parent.mkdir(parents=True)
        self.target().write_bytes(b"corrupt")
        with self.assertRaises(dl.DownloadError) as cm:
            dl.acquire(
                self.cfg, self.manifest, self.approval, execute=True, opener=ForbiddenOpener()
            )
        self.assertEqual(cm.exception.code, "D_EXISTING_MISMATCH")

    def test_cumulative_budget_includes_previous_runs(self):
        self._fail("D_TIMEOUT", fail_after=64)
        cfg = self.config(acquisition={"budget_bytes": self.manifest["total_bytes"] + 10})
        m = make_manifest(cfg)
        approval = approval_for(cfg, m)
        # 前回の記録は別ダイジェスト（予算が異なる）→ 記録の不一致として停止
        with self.assertRaises(dl.DownloadError) as cm:
            dl.acquire(cfg, m, approval, execute=True, opener=ForbiddenOpener())
        self.assertEqual(cm.exception.code, "D_RECORD")
        # 同じ manifest で再実行すると、前回の受信量を含めて予算を判定する
        # （R1-06 で記録の内部整合性を検査するため、累積・実行履歴・直近受信量を
        #   整合させて書き換える）
        record_path = self.cfg.revision_raw_dir / dl.RECORD_NAME
        record = json.loads(record_path.read_text())
        used = self.cfg.budget_bytes - 10
        record["runs"][-1].update(bytes_consumed=used, cumulative_after=used)
        record["cumulative_bytes_received"] = record["bytes_received"] = used
        record_path.write_text(json.dumps(record))
        with self.assertRaises(dl.DownloadError) as cm:
            dl.acquire(
                self.cfg, self.manifest, self.approval, execute=True, opener=ForbiddenOpener()
            )
        self.assertEqual(cm.exception.code, "D_BUDGET")

    def test_lock_prevents_concurrent_run(self):
        self.cfg.revision_raw_dir.mkdir(parents=True)
        (self.cfg.revision_raw_dir / dl.LOCK_NAME).write_text("")
        with self.assertRaises(dl.DownloadError) as cm:
            dl.acquire(
                self.cfg, self.manifest, self.approval, execute=True, opener=ForbiddenOpener()
            )
        self.assertEqual(cm.exception.code, "D_LOCKED")


class PathAndRedirectTests(TempDirTestCase):
    def test_local_path_traversal(self):
        base = self.root / "data" / "raw"
        base.mkdir(parents=True)
        for bad in ("../x.parquet", "/abs/x.parquet", "a/../../x", "a\\..\\x"):
            with self.subTest(bad=bad), self.assertRaises(dl.DownloadError) as cm:
                dl.local_path_for(base, bad)
            self.assertEqual(cm.exception.code, "D_PATH")

    def test_symlink_escape(self):
        base = self.root / "data" / "raw"
        (base / "20230501").parent.mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        (base / "20230501").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(dl.DownloadError):
            dl.local_path_for(base, "20230501/000000000000.parquet")

    def test_redirect_allowlist(self):
        self.assertTrue(dl.is_allowed_url("https://cas-bridge.xethub.hf.co/x?sig=1"))
        self.assertTrue(dl.is_allowed_url("https://huggingface.co/datasets/x"))
        for bad in (
            "http://huggingface.co/x",
            "https://evil.example/x",
            "https://hf.co.evil.io/x",
            "https://huggingface.co.evil.io/x",
            "file:///etc/passwd",
        ):
            self.assertFalse(dl.is_allowed_url(bad), bad)
        handler = dl._AllowlistRedirect()
        req = urllib.request.Request("https://huggingface.co/x")
        with self.assertRaises(dl.DownloadError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/y")
        self.assertEqual(handler.max_redirections, dl.MAX_REDIRECTS)


if __name__ == "__main__":
    unittest.main()
