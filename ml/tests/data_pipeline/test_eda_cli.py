"""EDA の集計の正確性・個別情報の非出力と、CLI の既定動作（通信しない）の回帰テスト."""

from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import unittest

import pyarrow as pa
from src.data_pipeline import eda, preprocess, split
from src.data_pipeline.config import ML_ROOT

from .helpers import TempDirTestCase, block_network, make_event, unblock_network

SCRIPT = ML_ROOT / "scripts" / "prepare_merrec.py"
_spec = importlib.util.spec_from_file_location("prepare_merrec", SCRIPT)
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

SECRETS = ("SECRET-NAME-QQQ", "SECRET-SESSION-ZZZ", "SECRET-SEQ-YYY", "SECRET-PRODUCT-WWW")


def setUpModule():  # noqa: N802
    block_network()


def tearDownModule():  # noqa: N802
    unblock_network()


def ev(item_id, minutes=0, **over):
    t = dt.datetime(2023, 5, 10, 12) + dt.timedelta(minutes=minutes)
    return make_event(item_id=item_id, stime=over.pop("stime", t), **over)


class EdaTests(TempDirTestCase):
    def test_event_aggregates_are_exact(self):
        s1 = [
            ev(1, 0, user_id=10, session_id="A", sequence_id="S", price=10.0),
            ev(1, 5, user_id=10, session_id="A", sequence_id="S", price=12.0),
            ev(2, 0, user_id=20, session_id="A", sequence_id="S", color="Red"),
        ]
        s2 = [
            ev(
                1,
                0,
                user_id=20,
                session_id="B",
                sequence_id="S",
                brand_id=8,
                stime=dt.datetime(2023, 6, 2),
            ),
            ev(3, 0, user_id=30, session_id="C", sequence_id="T", c0_name="UNLISTED-CAT"),
        ]
        shards = [self.shard("20230501/a.parquet", s1), self.shard("20230601/b.parquet", s2)]
        r = eda.event_eda(shards)
        self.assertEqual(r["events"], 5)
        self.assertEqual(r["unique_items"], 3)
        self.assertEqual(r["unique_users"], 3)
        self.assertEqual(r["sessions_user_session"], 4)  # (10,A) (20,A) (20,B) (30,C)
        self.assertEqual(r["sequences_user_sequence"], 3)  # (10,S) (20,S) (30,T)
        self.assertEqual(r["events_per_stime_month"], {"2023-05": 4, "2023-06": 1})
        self.assertEqual(r["items_with_price_change"], 1)
        self.assertEqual(r["items_with_attr_change"]["brand_id"], 1)
        self.assertEqual(r["missing_rate"]["color"], 4 / 5)
        self.assertEqual(r["label_counts"]["c0_name"], {"<other>": 1, "Women": 4})
        self.assertEqual(r["events_per_item"]["max"], 3)

    def test_empty_inputs(self):
        self.assertEqual(eda.event_eda([]), {"events": 0})
        self.assertEqual(eda.numeric_summary(pa.array([], pa.float64())), {"count": 0})
        empty = pa.table(
            {
                "split": pa.array([], pa.string()),
                "near_dup_excluded": pa.array([], pa.bool_()),
                "label_price": pa.array([], pa.float64()),
                "item_condition_id": pa.array([], pa.int64()),
            }
        )
        out = eda.item_eda(empty)
        self.assertEqual(out["train"]["items"], 0)

    def test_no_individual_values_and_test_labels_hidden(self):
        rows = [
            ev(
                424242,
                0,
                name=SECRETS[0],
                session_id=SECRETS[1],
                sequence_id=SECRETS[2],
                product_id=SECRETS[3],
                user_id=135791,
                price=33.0,
            ),
            ev(515151, 0, name="other thing words", stime=dt.datetime(2023, 10, 5), price=777.0),
        ]
        shards = [self.shard("20230501/a.parquet", rows)]
        cfg = self.config()
        items, _, stats = preprocess.build_price_items(shards)
        marked, _, record = split.split_items(items, cfg.splits, 42, cfg.sample_sizes, 2, 50)
        events, rec_stats = preprocess.build_rec_events(shards, b"k" * 32, 42, 1.0, cfg.splits)
        report = eda.build_eda(shards, marked, stats, record, rec_stats, None, "synthetic")
        text = json.dumps(report, ensure_ascii=False)
        for secret in (*SECRETS, "424242", "515151", "135791"):
            self.assertNotIn(secret, text)
        self.assertEqual(report["price_items"]["test"], {"items": 1})
        self.assertNotIn("777", json.dumps(report["price_items"]))
        self.assertIn("実測値ではない", report["note"])


class CliTests(TempDirTestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = cli.main(list(argv), out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def test_plan_is_offline_and_reports_gate(self):
        code, out, _ = self.run_cli("plan")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertFalse(data["gate"]["passed"])
        self.assertIn("G_NOT_APPROVED", data["gate"]["failures"])
        self.assertEqual(len(data["manifest"]["files"]), 12)

    def test_download_defaults_to_dry_run_and_execute_is_refused(self):
        code, out, _ = self.run_cli("download")
        self.assertEqual(code, 3)
        self.assertFalse(json.loads(out)["executed"])
        code, _, err = self.run_cli("download", "--execute")
        self.assertEqual(code, 3)
        self.assertIn("D_GATE", err)

    def test_check_approval_and_manifest_require_flags(self):
        self.assertEqual(self.run_cli("check-approval")[0], 3)
        self.assertEqual(self.run_cli("manifest")[0], 2)

    def test_real_source_requires_verified_files(self):
        code, _, err = self.run_cli("validate", "--source", "real")
        self.assertEqual(code, 1)
        self.assertIn("D_MISSING", err)

    def test_demo_synthetic_end_to_end(self):
        code, out, err = self.run_cli(
            "demo-synthetic", "--synthetic-dir", str(self.root / "syn"), "--n-items", "400"
        )
        self.assertEqual(code, 0, err)
        leak = json.loads((self.root / "syn" / "reports" / "leak_check.json").read_text())
        self.assertEqual(leak["status"], "passed")
        report = (self.root / "syn" / "reports" / "eda.json").read_text()
        self.assertNotIn("SYN-SESSION", report)
        self.assertNotIn("SYN-PRODUCT", report)
        self.assertTrue(
            (self.root / "syn" / "processed" / "price" / "holdout" / "test.parquet").exists()
        )


if __name__ == "__main__":
    unittest.main()
