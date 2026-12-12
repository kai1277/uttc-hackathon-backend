"""ML-00-D1-R1: データ処理の正確性・リーク検証・EDA・空データ・安全なエラー処理の回帰テスト."""

from __future__ import annotations

import copy
import datetime as dt
import http.client
import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from src.data_pipeline import download as dl
from src.data_pipeline import eda, fsutil, leakcheck, preprocess, quality, schema, split
from src.data_pipeline import manifest as mf
from src.data_pipeline.config import ML_ROOT

from .helpers import (
    FakeOpener,
    TempDirTestCase,
    approval_for,
    block_network,
    make_event,
    make_manifest,
    unblock_network,
)

SCRIPT = ML_ROOT / "scripts" / "prepare_merrec.py"
_spec = importlib.util.spec_from_file_location("prepare_merrec_r1", SCRIPT)
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

UTC = dt.UTC
T0 = dt.datetime(2023, 6, 10, 12)
SECRET = "SECRET-UPSTREAM-91c2"


def setUpModule():  # noqa: N802
    block_network()


def tearDownModule():  # noqa: N802
    unblock_network()


def ev(item_id, minutes=0, **over):
    over.setdefault("stime", T0 + dt.timedelta(minutes=minutes))
    return make_event(item_id=item_id, **over)


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------- R1-08 属性タイブレーク


class TieBreakTests(TempDirTestCase):
    SOURCE_COLUMNS = ("source_file", "source_row")

    def build(self, shards):
        return preprocess.build_price_items([self.shard(label, rows) for label, rows in shards])

    def variants(self, a, b):
        labels = ("20230601/000000000000.parquet", "20230601/000000000001.parquet")
        out = []
        for rows in ([a, b], [b, a]):
            # 同一シャード内の行順、およびシャードをまたぐ配置・シャード順の反転
            out.append([(labels[0], rows)])
            out.append([(labels[0], [rows[0]]), (labels[1], [rows[1]])])
            out.append([(labels[1], [rows[0]]), (labels[0], [rows[1]])])
        return out

    def test_null_and_empty_string_resolve_identically_regardless_of_order(self):
        """Codex 再現: 同一商品・同一時刻・同一価格で color=None と color="" の 2 行."""
        a, b = ev(1, color=None), ev(1, color="")
        results = []
        for shards in self.variants(a, b):
            self.tearDown()
            self.setUp()
            items, _, stats = self.build(shards)
            row = items.to_pylist()[0]
            results.append({k: v for k, v in row.items() if k not in self.SOURCE_COLUMNS})
            self.assertEqual(stats["attr_conflict"], 1)  # 実際に属性が異なる → 競合として記録
        self.assertTrue(all(r == results[0] for r in results))
        self.assertIsNone(results[0]["color"])  # 型タグ "null" < "str"
        self.assertTrue(results[0]["attr_conflict"])

    def test_numeric_vs_string_and_product_id_are_typed(self):
        a = ev(1, size_name="1", product_id="P-B")
        b = ev(1, size_name=None, product_id="P-A")
        firsts = set()
        for shards in self.variants(a, b):
            self.tearDown()
            self.setUp()
            items, _, _ = self.build(shards)
            r = items.to_pylist()[0]
            firsts.add((r["size_name"], r["product_id"]))
        self.assertEqual(len(firsts), 1)

    def test_semantically_identical_rows_differ_only_in_provenance(self):
        a = ev(1, event_id="item_view")
        b = ev(1, event_id="item_like")  # 価格・属性は同一（イベント種別は特徴量ではない）
        rows = []
        for shards in self.variants(a, b):
            self.tearDown()
            self.setUp()
            items, _, stats = self.build(shards)
            rows.append(items.to_pylist()[0])
            self.assertEqual(stats["attr_conflict"], 0)
        stripped = [{k: v for k, v in r.items() if k not in self.SOURCE_COLUMNS} for r in rows]
        self.assertTrue(all(r == stripped[0] for r in stripped))
        # 由来列は物理位置の辞書順最小（ラベル・属性には影響しない）
        self.assertEqual(rows[1]["source_file"], "20230601/000000000000.parquet")

    def test_snapshot_tie_break_is_order_independent(self):
        cfg = self.config()
        snaps = []
        for rows in ([ev(1, color=None), ev(1, color="")], [ev(1, color=""), ev(1, color=None)]):
            self.tearDown()
            self.setUp()
            events, _ = preprocess.build_rec_events(
                [self.shard("20230601/000000000000.parquet", rows)], b"k" * 32, 42, 1.0, cfg.splits
            )
            # 全行入れ替え（イベント表の行順も反転）
            for table in (events, events.take(pa.array(range(events.num_rows - 1, -1, -1)))):
                snaps.append(
                    preprocess.latest_snapshot_as_of(table, T0.replace(tzinfo=UTC)).to_pylist()
                )
        self.assertTrue(all(s == snaps[0] for s in snaps))
        self.assertIsNone(snaps[0][0]["color"])


# ---------------------------------------------------------------- R1-10 EDA


class EdaR1Tests(TempDirTestCase):
    def test_codex_case_missing_ids_and_infinite_price(self):
        rows = [
            ev(None, user_id=None, price=5.0),
            ev(1, user_id=1, price=10.0),
            ev(1, 5, user_id=1, price=float("inf")),
        ]
        r = eda.event_eda([self.shard("20230601/a.parquet", rows)])
        self.assertEqual((r["unique_items"], r["unique_users"]), (1, 1))
        self.assertEqual(r["items_with_price_change"], 0)
        self.assertEqual(r["items_with_valid_and_invalid_price"], 1)
        self.assertEqual((r["events"], r["events_with_item_id"], r["rows_item_id_null"]), (3, 2, 1))
        self.assertEqual(r["price_counts"]["posinf"], 1)
        self.assertEqual(r["price_valid_summary"]["max"], 10.0)
        json.dumps(r, allow_nan=False)  # 非有限数値を含まない

    def test_composite_keys_require_all_components(self):
        rows = [
            ev(1, user_id=None, session_id="A", sequence_id="S"),
            ev(2, user_id=7, session_id="  ", sequence_id=None),
            ev(3, user_id=7, session_id="B", sequence_id="T"),
        ]
        r = eda.event_eda([self.shard("20230601/a.parquet", rows)])
        self.assertEqual((r["sessions_user_session"], r["sequences_user_sequence"]), (1, 1))
        self.assertEqual((r["rows_invalid_session_key"], r["rows_invalid_sequence_key"]), (2, 2))

    def test_nan_neginf_and_nonpositive_are_distinguished(self):
        rows = [
            ev(1, price=float("nan")),
            ev(2, price=float("-inf")),
            ev(3, price=0.0),
            ev(4, price=None),
            ev(5, price=3.0),
        ]
        r = eda.event_eda([self.shard("20230601/a.parquet", rows)])
        self.assertEqual(
            r["price_counts"],
            {"valid": 1, "null": 1, "nan": 1, "posinf": 0, "neginf": 1, "nonpositive_finite": 1},
        )
        self.assertEqual(eda.numeric_summary(pa.array([float("inf"), None])), {"count": 0})

    def test_sequence_length_categories(self):
        cfg = self.config()
        rows = [
            ev(1, 0, user_id=1, sequence_id="K", sequence_length=3),  # known, partial
            ev(2, 0, user_id=2, sequence_id="U", sequence_length=None),  # unknown
            ev(3, 0, user_id=3, sequence_id="I", sequence_length=2),
            ev(4, 1, user_id=3, sequence_id="I", sequence_length=5),  # inconsistent
        ]
        _, stats = preprocess.build_rec_events(
            [self.shard("20230601/a.parquet", rows)], b"k" * 32, 42, 1.0, cfg.splits
        )
        self.assertEqual(
            (
                stats["sequences_known_length"],
                stats["sequences_unknown_length"],
                stats["sequences_inconsistent_length"],
            ),
            (1, 1, 1),
        )
        self.assertEqual(stats["sequence_partial_rate"], 1 / 3)
        self.assertEqual(stats["sequence_partial_rate_known_length"], 1.0)
        self.assertEqual(stats["missing_event_rate_known_length"], 2 / 3)


# ---------------------------------------------------------------- R1-11 空データ


class EmptyDataTests(TempDirTestCase):
    def syn(self, rows_by_label):
        base = self.root / "syn"
        for label, rows in rows_by_label.items():
            self.shard_at(base / "raw" / label, rows)
        return base

    def shard_at(self, path, rows):
        from src.data_pipeline.synthetic import write_shard

        write_shard(path, rows)

    def run_steps(self, base, steps=("validate", "build-price", "split")):
        results = []
        for step in steps:
            results.append((step, *run_cli(step, "--synthetic-dir", str(base))))
        return results

    def test_empty_and_fully_excluded_inputs_stop_with_data_insufficient(self):
        cases = {
            "empty": [],
            "all-invalid-price": [ev(i, price=float("nan")) for i in range(1, 4)],
            "all-null-time": [ev(i, stime=None) for i in range(1, 4)],
            "all-out-of-period": [ev(i, stime=dt.datetime(2023, 12, 1)) for i in range(1, 4)],
            "no-test-items": [ev(i, name=f"distinct words {i}") for i in range(1, 4)],
        }
        for name, rows in cases.items():
            with self.subTest(case=name):
                base = self.syn({"20230601/000000000000.parquet": rows}).with_name(f"syn-{name}")
                shutil.move(str(self.root / "syn"), base)
                results = self.run_steps(base)
                for step, code, _, err in results[:2]:
                    self.assertEqual(code, 0, (step, err))
                _, code, _, err = results[2]
                self.assertEqual(code, 4)
                self.assertIn("E_DATA_INSUFFICIENT", err)
                self.assertNotIn("Traceback", err)
                price = base / "processed" / "price"
                self.assertFalse((price / "train.parquet").exists())
                self.assertFalse((price / "holdout" / "test.parquet").exists())
                record = json.loads((price / "split_record.json").read_text())
                self.assertEqual(record["data_status"], "insufficient")
                items = pq.read_table(base / "interim" / "price_items_all.parquet")
                self.assertEqual(items.schema, schema.PRICE_ITEMS_SCHEMA)  # 空でも同じスキーマ
                code, _, err = run_cli("leak-check", "--synthetic-dir", str(base))
                self.assertEqual(code, 1)
                self.assertIn("I_FILE_MISSING", err)  # 学習可能なデータとして扱わない

    def test_stale_split_outputs_are_removed_when_insufficient(self):
        base = self.root / "syn-stale"
        code, _, err = run_cli("demo-synthetic", "--synthetic-dir", str(base), "--n-items", "600")
        self.assertEqual(code, 0, err)
        shutil.rmtree(base / "raw")
        self.shard_at(base / "raw" / "20230601" / "000000000000.parquet", [])
        self.run_steps(base, ("build-price",))
        code, _, _ = run_cli("split", "--synthetic-dir", str(base))
        self.assertEqual(code, 4)
        self.assertFalse((base / "processed" / "price" / "train.parquet").exists())

    def test_empty_rec_events_and_empty_split_units(self):
        cfg = self.config()
        events, stats = preprocess.build_rec_events(
            [self.shard("20230601/a.parquet", [ev(1, user_id=None)])],
            b"k" * 32,
            42,
            1.0,
            cfg.splits,
        )
        self.assertEqual(events.schema, schema.REC_EVENTS_SCHEMA)
        self.assertEqual((events.num_rows, stats["events_selected"]), (0, 0))
        leakcheck.check_rec_events(events, stats, cfg.splits)
        marked, out, record = split.split_items(
            schema.PRICE_ITEMS_SCHEMA.empty_table(), cfg.splits, 42, cfg.sample_sizes, 2, 50
        )
        self.assertEqual(marked.schema, schema.PRICE_SPLIT_SCHEMA)
        self.assertIn("no_items", record["insufficient"])


# ---------------------------------------------------------------- R1-09 リーク検証（破損検出）


class LeakCheckCorruptionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.golden = Path(cls._tmp.name).resolve() / "golden"
        code, _, err = run_cli(
            "demo-synthetic", "--synthetic-dir", str(cls.golden), "--n-items", "3000"
        )
        assert code == 0, err

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        self.base = Path(self._tmp.name).resolve() / f"case-{self.id().rsplit('.', 1)[1]}"
        shutil.copytree(self.golden, self.base)
        self.price = self.base / "processed" / "price"
        self.rec = self.base / "processed" / "rec"

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def check(self, *codes):
        rc, out, err = run_cli("leak-check", "--synthetic-dir", str(self.base))
        self.assertEqual(rc, 1, out)
        self.assertTrue(any(c in err for c in codes), err)
        self.assertNotIn("Traceback", err)
        return err

    def table(self, rel):
        return pq.read_table(self.price / rel)

    def write(self, table, path):
        pq.write_table(table, path)

    def set_col(self, table, name, values, type_=None):
        idx = table.schema.get_field_index(name)
        return table.set_column(
            idx, table.schema.field(name), pa.array(values, type_ or table.schema.field(name).type)
        )

    def test_golden_output_passes(self):
        rc, out, err = run_cli("leak-check", "--synthetic-dir", str(self.base))
        self.assertEqual(rc, 0, err)
        result = json.loads(out)
        self.assertGreater(result["price"]["earliest_checked"], 0)
        self.assertEqual(
            set(result["price"]["earliest_checked_by_split"]), {"train", "valid", "test"}
        )

    def test_train_and_test_files_swapped(self):
        """Codex 再現 1: Train と Test の物理ファイルを交換."""
        train, test = self.price / "train.parquet", self.price / "holdout" / "test.parquet"
        tmp = self.price / "swap.tmp"
        os.replace(train, tmp)
        os.replace(test, train)
        os.replace(tmp, test)
        self.check("I_SPLIT_FILE_MISMATCH")

    def test_split_column_rewritten_after_swap(self):
        train = self.table("train.parquet")
        test = self.table("holdout/test.parquet")
        self.write(
            self.set_col(test, "split", ["train"] * test.num_rows), self.price / "train.parquet"
        )
        self.write(
            self.set_col(train, "split", ["test"] * train.num_rows),
            self.price / "holdout" / "test.parquet",
        )
        self.check("I_SPLIT_TIME_ORDER")

    def test_split_column_value_changed(self):
        valid = self.table("valid.parquet")
        values = valid["split"].to_pylist()
        values[0] = "test"
        self.write(self.set_col(valid, "split", values), self.price / "valid.parquet")
        self.check("I_SPLIT_FILE_MISMATCH")

    def test_forbidden_column_added(self):
        """Codex 再現 2: 価格予測用データに user_id を追加."""
        train = self.table("train.parquet")
        self.write(
            train.append_column("user_id", pa.array(range(train.num_rows), pa.int64())),
            self.price / "train.parquet",
        )
        err = self.check("I_FORBIDDEN_COLUMNS")
        self.assertNotIn("Traceback", err)

    def test_unknown_column_added(self):
        valid = self.table("valid.parquet")
        self.write(
            valid.append_column("extra_signal", pa.array([1] * valid.num_rows)),
            self.price / "valid.parquet",
        )
        self.check("I_OUTPUT_SCHEMA")

    def test_extract_features_rejects_forbidden_columns(self):
        train = self.table("train.parquet")
        self.assertEqual(
            schema.extract_features(train).column_names, list(schema.PRICE_FEATURE_COLUMNS)
        )
        with self.assertRaises(schema.SchemaError) as cm:
            schema.extract_features(
                train.append_column("session_id", pa.array(["s"] * train.num_rows))
            )
        self.assertEqual(cm.exception.code, "S_FORBIDDEN_COLUMNS")

    def test_near_dup_key_altered(self):
        test = self.table("holdout/test.parquet")
        excluded = test["near_dup_excluded"].to_pylist()
        self.assertTrue(any(excluded))
        keys = test["near_dup_key"].to_pylist()
        flags = list(excluded)
        reasons = test["near_dup_reason"].to_pylist()
        i = excluded.index(True)
        keys[i], flags[i], reasons[i] = "0" * 24, False, None  # キーを改変して除外を解除
        t = self.set_col(test, "near_dup_key", keys)
        t = self.set_col(t, "near_dup_excluded", flags)
        t = self.set_col(t, "near_dup_reason", reasons)
        self.write(t, self.price / "holdout" / "test.parquet")
        self.check("I_NEAR_DUP_KEY_MISMATCH")

    def test_near_dup_flag_cleared(self):
        test = self.table("holdout/test.parquet")
        flags = test["near_dup_excluded"].to_pylist()
        flags[flags.index(True)] = False
        self.write(
            self.set_col(test, "near_dup_excluded", flags), self.price / "holdout" / "test.parquet"
        )
        self.check("I_NEAR_DUP_FLAG_MISMATCH", "I_NEAR_DUP_ACROSS_SPLITS")

    def test_near_dup_key_rewritten_on_retained_item(self):
        valid = self.table("valid.parquet")
        keys = valid["near_dup_key"].to_pylist()
        keys[0] = self.table("train.parquet")["near_dup_key"][0].as_py()
        self.write(self.set_col(valid, "near_dup_key", keys), self.price / "valid.parquet")
        self.check("I_NEAR_DUP_KEY_MISMATCH", "I_NEAR_DUP_ACROSS_SPLITS")

    def test_sample_hash_tampered(self):
        valid = self.table("valid.parquet")
        hashes = valid["sample_hash"].to_pylist()
        hashes[0] = 0.0
        self.write(self.set_col(valid, "sample_hash", hashes), self.price / "valid.parquet")
        self.check("I_SAMPLE_HASH")

    def test_later_observation_substituted(self):
        """最早観測行を、同じ分割内の後の観測行（実在する行）に差し替える."""
        cfg = cli.load_config()
        shards = sorted(
            (p.relative_to(self.base / "raw").as_posix(), p)
            for p in (self.base / "raw").glob("2023??01/*.parquet")
        )
        train = self.table("train.parquet")
        sample_ids = set(
            leakcheck.verification_sample(train, cfg.data_seed, leakcheck.DEFAULT_PER_STRATUM)[
                "item_id"
            ].to_pylist()
        )
        later = None
        for label, path in shards:
            raw = quality.read_shard(
                path, ("item_id", "stime", "price", "product_id", *schema.PRICE_FEATURE_COLUMNS)
            )
            for row_idx, r in enumerate(raw.to_pylist()):
                if r["item_id"] not in sample_ids:
                    continue
                row = train.filter(pc.equal(train["item_id"], r["item_id"])).to_pylist()[0]
                if (
                    row["first_seen_utc"] < r["stime"] < cfg.splits.valid_start.replace(tzinfo=UTC)
                    and r["price"] == row["label_price"]
                ):
                    later = (label, row_idx, r)
                    break
            if later:
                break
        self.assertIsNotNone(later, "synthetic data must contain a later observation")
        label, row_idx, r = later
        rows = train.to_pylist()
        for row in rows:
            if row["item_id"] == r["item_id"]:
                row.update(
                    first_seen_utc=r["stime"],
                    source_file=label,
                    source_row=row_idx,
                    label_price=r["price"],
                )
                row.update({c: r[c] for c in schema.PRICE_FEATURE_COLUMNS})
                row["product_id"] = r["product_id"]
        self.write(pa.Table.from_pylist(rows, schema=train.schema), self.price / "train.parquet")
        self.check("I_NOT_EARLIEST")

    def test_label_from_other_row(self):
        train = self.table("train.parquet")
        sample = leakcheck.verification_sample(train, 42, leakcheck.DEFAULT_PER_STRATUM)
        target = sample["item_id"][0].as_py()
        labels = [
            p + 1.0 if i == target else p
            for i, p in zip(
                train["item_id"].to_pylist(), train["label_price"].to_pylist(), strict=True
            )
        ]
        self.write(self.set_col(train, "label_price", labels), self.price / "train.parquet")
        self.check("I_LABEL_ATTR_PROVENANCE")

    def test_rec_event_replaced_with_duplicate(self):
        """Codex 再現 3: 推薦イベントを同一イベントの複製に置換."""
        events = pq.read_table(self.rec / "events.parquet")
        rows = events.to_pylist()
        rows[1] = dict(rows[0])
        pq.write_table(
            pa.Table.from_pylist(rows, schema=events.schema), self.rec / "events.parquet"
        )
        self.check("I_REC_DUPLICATE")

    def test_rec_events_mass_duplicated(self):
        events = pq.read_table(self.rec / "events.parquet")
        first = events.slice(0, 1)
        dup = pa.concat_tables([first] * events.num_rows)
        pq.write_table(dup, self.rec / "events.parquet")
        self.check("I_REC_DUPLICATE")

    def test_rec_event_order_broken(self):
        events = pq.read_table(self.rec / "events.parquet")
        idx = list(range(events.num_rows))
        idx[0], idx[-1] = idx[-1], idx[0]
        pq.write_table(events.take(pa.array(idx)), self.rec / "events.parquet")
        self.check("I_REC_ORDER")

    def test_rec_event_dropped_with_consistent_stats(self):
        events = pq.read_table(self.rec / "events.parquet")
        pq.write_table(events.slice(1), self.rec / "events.parquet")
        self.check("I_EVENT_HISTORY_LOST")
        stats = json.loads((self.rec / "rec_stats.json").read_text())
        stats["events_output"] -= 1
        stats["duplicate_events_removed"] += 1  # 件数だけを整合させても元シャード照合で検出
        (self.rec / "rec_stats.json").write_text(json.dumps(stats))
        self.check("I_EVENT_HISTORY_LOST")

    def test_rec_raw_user_id_added(self):
        events = pq.read_table(self.rec / "events.parquet")
        pq.write_table(
            events.append_column("user_id", pa.array([1] * events.num_rows, pa.int64())),
            self.rec / "events.parquet",
        )
        self.check("I_RAW_USER_ID")

    def test_required_files_missing_or_corrupt(self):
        for rel, code in (
            ("price/valid.parquet", "I_FILE_MISSING"),
            ("price/holdout/test.parquet", "I_FILE_MISSING"),
            ("price/excluded_out_of_period.parquet", "I_FILE_MISSING"),
            ("rec/events.parquet", "E_INPUT_MISSING"),
            ("price/split_record.json", "E_INPUT_MISSING"),
        ):
            with self.subTest(rel=rel):
                self.tearDown()
                self.setUp()
                (self.base / "processed" / rel).unlink()
                self.check(code)
        self.tearDown()
        self.setUp()
        (self.price / "train.parquet").write_bytes(b"PAR1" + SECRET.encode() + b"PAR1")
        err = self.check("I_FILE_UNREADABLE")
        self.assertNotIn(SECRET, err)

    def test_public_split_output_hides_test_distribution(self):
        rc, out, err = run_cli("split", "--synthetic-dir", str(self.base))
        self.assertEqual(rc, 0, err)
        shown = json.loads(out)
        self.assertNotIn("price_band_before", shown["splits"]["test"])
        self.assertIn("price_band_before", shown["splits"]["valid"])
        internal = json.loads((self.price / "split_record.json").read_text())
        self.assertIn("price_band_before", internal["splits"]["test"])
        per = internal["sampling"]["per_split"]
        self.assertEqual(set(per), {"dev", "main", "compare"})
        self.assertIn("insufficient_sample", per["main"]["warnings"])
        eda_report = json.loads((self.base / "reports" / "eda.json").read_text())
        self.assertNotIn("price_band_before", eda_report["split"]["splits"]["test"])


# ---------------------------------------------------------------- R1-12 安全なエラー処理・P02 鍵


class SafeErrorTests(TempDirTestCase):
    def assert_no_secret(self, code, out, err, expected):
        self.assertEqual(code, 1, err)
        self.assertIn(expected, err)
        for text in (out, err):
            self.assertNotIn(SECRET, text)
            self.assertNotIn("Traceback", text)

    def test_metadata_bad_status_line_is_not_echoed(self):
        opener = FakeOpener(lambda url: http.client.BadStatusLine(SECRET))
        with mock.patch.object(mf, "metadata_opener", lambda: opener):
            code, out, err = run_cli("manifest", "--fetch-metadata")
        self.assert_no_secret(code, out, err, "E_PROTOCOL")

    def temp_cli_config(self):
        cfg = self.config()
        manifest = make_manifest(cfg)
        approval = approval_for(cfg, manifest)
        fsutil.atomic_write_json(cfg.ml_root, cfg.manifest_path, manifest)
        lines = [f"{k} = {json.dumps(v)}" for k, v in approval.items()]
        cfg.approval_path.write_text("\n".join(lines) + "\n")
        return cfg

    def test_download_errors_do_not_leak_upstream_text(self):
        cfg = self.temp_cli_config()
        for exc, expected in (
            (http.client.BadStatusLine(SECRET), "D_PROTOCOL"),
            (http.client.IncompleteRead(SECRET.encode()), "D_PROTOCOL"),
            (OSError(SECRET), "D_NETWORK"),
            (RuntimeError(SECRET), "D_INTERNAL"),
        ):
            with self.subTest(exc=type(exc).__name__):
                shutil.rmtree(cfg.raw_dir, ignore_errors=True)
                opener = FakeOpener(lambda url, e=exc: e)
                with (
                    mock.patch.object(cli, "load_config", lambda *a: cfg),
                    mock.patch.object(dl, "download_opener", lambda o=opener: o),
                ):
                    code, out, err = run_cli("download", "--execute")
                self.assert_no_secret(code, out, err, expected)
                record = (cfg.revision_raw_dir / dl.RECORD_NAME).read_text()
                self.assertNotIn(SECRET, record)

    def test_corrupt_parquet_and_local_io_failures(self):
        base = self.root / "syn"
        bad = base / "raw" / "20230601" / "000000000000.parquet"
        bad.parent.mkdir(parents=True)
        bad.write_bytes(SECRET.encode())
        code, out, err = run_cli("validate", "--synthetic-dir", str(base))
        self.assert_no_secret(code, out, err, "S_UNREADABLE")
        code, _, _ = run_cli(
            "demo-synthetic", "--synthetic-dir", str(self.root / "ok"), "--n-items", "100"
        )
        self.assertEqual(code, 0)

        def fail_write(*a, **k):
            raise OSError(f"{SECRET} /private/path")

        with mock.patch.object(fsutil, "atomic_write_bytes", fail_write):
            code, out, err = run_cli("validate", "--synthetic-dir", str(self.root / "ok"))
        self.assert_no_secret(code, out, err, "E_LOCAL_IO")
        with mock.patch.object(eda, "build_eda", side_effect=RuntimeError(SECRET)):
            code, out, err = run_cli("eda", "--synthetic-dir", str(self.root / "ok"))
        self.assert_no_secret(code, out, err, "E_UNEXPECTED")
        (self.root / "ok" / "interim" / "price_stats.json").write_text("{" + SECRET)
        code, out, err = run_cli("eda", "--synthetic-dir", str(self.root / "ok"))
        self.assert_no_secret(code, out, err, "E_INPUT_CORRUPT")

    def test_invalid_config_file(self):
        bad = self.root / "bad.toml"
        bad.write_text(f'[dataset]\nrevision = "{SECRET}"\n')
        code, out, err = run_cli("--config", str(bad), "plan")
        self.assert_no_secret(code, out, err, "error:")
        bad.write_bytes(b"\xff\xfe" + SECRET.encode())
        code, out, err = run_cli("--config", str(bad), "plan")
        self.assert_no_secret(code, out, err, "error:")

    def test_pseudonym_key_management(self):
        base = self.root / "syn"
        code, _, err = run_cli("demo-synthetic", "--synthetic-dir", str(base), "--n-items", "100")
        self.assertEqual(code, 0, err)
        key = base / "pseudonym.key"
        self.assertEqual(len(key.read_bytes()), 32)
        self.assertEqual(os.stat(key).st_mode & 0o777, 0o600)
        original = key.read_bytes()
        for setup, expected in (
            (lambda: os.chmod(key, 0o644), "K_PERMISSIONS"),
            (lambda: key.write_bytes(b"short"), "K_INVALID"),
            (lambda: key.write_bytes(b"x" * 64), "K_INVALID"),
            (lambda: key.unlink(), "K_MISSING_WITH_OUTPUTS"),
        ):
            with self.subTest(expected=expected):
                key.unlink(missing_ok=True)
                fd = os.open(key, os.O_CREAT | os.O_WRONLY, 0o600)
                os.write(fd, original)
                os.close(fd)
                setup()
                code, out, err = run_cli("build-rec", "--synthetic-dir", str(base))
                self.assertEqual(code, 1, err)
                self.assertIn(expected, err)
                self.assertNotIn(original.hex(), out + err)
        self.assertFalse(key.exists())  # 生成物があるのに鍵がない場合は自動生成しない
        key.symlink_to(self.root / "elsewhere.key")
        code, _, err = run_cli("build-rec", "--synthetic-dir", str(base))
        self.assertEqual(code, 1)
        self.assertIn("P_SYMLINK", err)
        self.assertFalse((self.root / "elsewhere.key").exists())


class SyntheticReproducibilityTests(TempDirTestCase):
    def test_two_runs_are_semantically_identical(self):
        outputs = []
        for name in ("a", "b"):
            base = self.root / name
            code, _, err = run_cli(
                "demo-synthetic", "--synthetic-dir", str(base), "--n-items", "300"
            )
            self.assertEqual(code, 0, err)
            tables = {
                rel: pq.read_table(base / "processed" / rel)
                for rel in (
                    "price/train.parquet",
                    "price/valid.parquet",
                    "price/holdout/test.parquet",
                    "rec/events.parquet",
                )
            }
            reports = {
                rel: json.loads((base / rel).read_text())
                for rel in ("processed/price/split_record.json", "interim/price_stats.json")
            }
            outputs.append((tables, reports, copy.deepcopy(base.name)))
        (ta, ra, _), (tb, rb, _) = outputs
        for rel in ta:
            if rel == "rec/events.parquet":
                # 仮名 ID は実行ごとの鍵に依存するため除外して比較する
                a, b = (
                    ta[rel].drop_columns(["user_pseudo_id"]),
                    tb[rel].drop_columns(["user_pseudo_id"]),
                )
                self.assertTrue(
                    a.sort_by(
                        [(c, "ascending") for c in ("stime", "item_id", "event_id", "sequence_id")]
                    ).equals(
                        b.sort_by(
                            [
                                (c, "ascending")
                                for c in ("stime", "item_id", "event_id", "sequence_id")
                            ]
                        )
                    )
                )
            else:
                self.assertTrue(ta[rel].equals(tb[rel]), rel)
        self.assertEqual(ra, rb)


if __name__ == "__main__":
    unittest.main()
