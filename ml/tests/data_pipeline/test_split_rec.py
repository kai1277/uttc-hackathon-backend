"""時系列分割・近似重複・サンプリング・推薦評価用データの回帰テスト（合成データのみ）."""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import unittest

import pyarrow as pa
from src.data_pipeline import preprocess, quality, split
from src.data_pipeline.config import ML_ROOT

from .helpers import TempDirTestCase, block_network, make_event, unblock_network

UTC = dt.UTC


def setUpModule():  # noqa: N802
    block_network()


def tearDownModule():  # noqa: N802
    unblock_network()


def ev(item_id, stime, **over):
    return make_event(item_id=item_id, stime=stime, **over)


class SplitTests(TempDirTestCase):
    def items_from(self, rows, label="20230501/000000000000.parquet"):
        items, _, _ = preprocess.build_price_items([self.shard(label, rows)])
        return items

    def run_split(self, items, **cfg_over):
        cfg = self.config(**cfg_over)
        return split.split_items(
            items,
            cfg.splits,
            cfg.data_seed,
            cfg.sample_sizes,
            cfg.generic_title_max_tokens,
            cfg.generic_title_min_count,
        ), cfg

    def test_month_boundaries_in_utc(self):
        rows = [
            ev(1, dt.datetime(2023, 4, 30, 23, 59, 59, 999999)),
            ev(2, dt.datetime(2023, 5, 1, 0, 0, 0)),
            ev(3, dt.datetime(2023, 8, 31, 23, 59, 59, 999999)),
            ev(4, dt.datetime(2023, 9, 1, 0, 0, 0)),
            ev(5, dt.datetime(2023, 9, 30, 23, 59, 59, 999999)),
            ev(6, dt.datetime(2023, 10, 1, 0, 0, 0)),
            ev(7, dt.datetime(2023, 10, 31, 23, 59, 59, 999999)),
            ev(8, dt.datetime(2023, 11, 1, 0, 0, 0)),
        ]
        rows = [dict(r, name=f"unique title number {r['item_id']} x") for r in rows]
        (marked, out, record), cfg = self.run_split(self.items_from(rows))
        got = dict(zip(marked["item_id"].to_pylist(), marked["split"].to_pylist(), strict=True))
        self.assertEqual(
            got, {2: "train", 3: "train", 4: "valid", 5: "valid", 6: "test", 7: "test"}
        )
        self.assertEqual(sorted(out["item_id"].to_pylist()), [1, 8])
        self.assertEqual(record["out_of_period"], 2)
        quality.check_price_invariants(marked, cfg.splits)

    def test_item_is_split_by_its_earliest_observation_only(self):
        rows = [
            ev(1, dt.datetime(2023, 8, 31, 23, 0)),
            ev(1, dt.datetime(2023, 9, 15)),
            ev(1, dt.datetime(2023, 10, 15)),
        ]
        (marked, _, _), _ = self.run_split(self.items_from(rows))
        self.assertEqual(marked["split"].to_pylist(), ["train"])
        self.assertEqual(marked.num_rows, 1)

    def test_near_duplicates_are_removed_from_later_splits_only(self):
        base = {"c2_id": 111, "brand_id": 7}
        rows = [
            ev(1, dt.datetime(2023, 6, 1), name="Nike Air  Shoes!!", **base),
            ev(2, dt.datetime(2023, 9, 5), name="nike air shoes", **base),  # train と重複
            ev(3, dt.datetime(2023, 9, 6), name="Lamp Classic Brass", **base),
            ev(4, dt.datetime(2023, 10, 2), name="lamp classic brass", **base),  # valid と重複
            ev(5, dt.datetime(2023, 10, 3), name="NIKE AIR SHOES", **base),  # train と重複
            ev(6, dt.datetime(2023, 10, 4), name="nike air shoes", c2_id=999, brand_id=7),
            ev(7, dt.datetime(2023, 6, 2), name="Desk Organizer Wood", **base),
            ev(8, dt.datetime(2023, 6, 3), name="desk organizer wood", **base),  # train 内は残す
        ]
        (marked, _, record), cfg = self.run_split(self.items_from(rows))
        reasons = dict(
            zip(marked["item_id"].to_pylist(), marked["near_dup_reason"].to_pylist(), strict=True)
        )
        self.assertEqual(reasons[2], "near_dup_of_train")
        self.assertEqual(reasons[4], "near_dup_of_valid")
        self.assertEqual(reasons[5], "near_dup_of_train")
        for kept in (1, 3, 6, 7, 8):
            self.assertIsNone(reasons[kept], kept)
        splits_ = dict(zip(marked["item_id"].to_pylist(), marked["split"].to_pylist(), strict=True))
        self.assertEqual(splits_[2], "valid")  # 除外のみで他の分割へ移動しない
        self.assertEqual(
            record["splits"]["test"]["excluded_by_reason"],
            {"near_dup_of_valid": 1, "near_dup_of_train": 1},
        )
        self.assertEqual(record["splits"]["valid"]["items_before_near_dup"], 2)
        self.assertEqual(record["splits"]["valid"]["items_after_near_dup"], 1)
        quality.check_price_invariants(marked, cfg.splits)

    def test_strict_key_for_short_titles_and_missing_brand(self):
        rows = [
            ev(
                1,
                dt.datetime(2023, 6, 1),
                name="iPhone case",
                brand_id=0,
                brand_name=None,
                item_condition_id=1,
            ),
            ev(
                2,
                dt.datetime(2023, 9, 2),
                name="iphone case",
                brand_id=0,
                brand_name=None,
                item_condition_id=3,
            ),  # 状態が異なる → 重複とみなさない
            ev(
                3,
                dt.datetime(2023, 9, 3),
                name="iphone case",
                brand_id=0,
                brand_name=None,
                item_condition_id=1,
            ),  # 厳格キーも一致 → 除外
        ]
        (marked, _, record), _ = self.run_split(self.items_from(rows))
        reasons = dict(
            zip(marked["item_id"].to_pylist(), marked["near_dup_reason"].to_pylist(), strict=True)
        )
        self.assertIsNone(reasons[2])
        self.assertEqual(reasons[3], "near_dup_of_train")
        self.assertEqual(record["near_duplicate"]["strict_key_items"], 3)

    def test_generic_title_threshold_uses_train_only(self):
        rows = [
            ev(i, dt.datetime(2023, 9, 2), name="vintage leather wallet brown") for i in range(1, 4)
        ]
        rows.append(
            ev(
                10,
                dt.datetime(2023, 6, 1),
                name="vintage leather wallet brown",
                item_condition_id=5,
            )
        )
        (marked, _, record), _ = self.run_split(
            self.items_from(rows), near_duplicate={"generic_title_min_count": 2}
        )
        # valid に同じタイトルが 3 件あっても、train には 1 件のみ → 汎用タイトルではない
        self.assertEqual(record["near_duplicate"]["generic_titles_in_train"], 0)
        self.assertEqual(sum(marked["near_dup_excluded"].to_pylist()), 3)

    def test_invariant_violations_are_detected(self):
        rows = [
            ev(1, dt.datetime(2023, 6, 1), name="alpha beta gamma"),
            ev(2, dt.datetime(2023, 9, 2), name="alpha beta gamma"),
        ]
        (marked, _, _), cfg = self.run_split(self.items_from(rows))
        dup = pa.concat_tables([marked, marked.slice(0, 1)])
        with self.assertRaises(quality.InvariantError) as cm:
            quality.check_price_invariants(dup, cfg.splits)
        self.assertEqual(cm.exception.code, "I_ITEM_IN_MULTIPLE_ROWS")
        idx = marked.schema.get_field_index("split")
        moved = marked.set_column(idx, "split", pa.array(["valid", "valid"]))
        with self.assertRaises(quality.InvariantError) as cm:
            quality.check_price_invariants(moved, cfg.splits)
        self.assertEqual(cm.exception.code, "I_SPLIT_TIME_ORDER")
        idx = marked.schema.get_field_index("near_dup_excluded")
        leaked = marked.set_column(idx, "near_dup_excluded", pa.array([False, False]))
        with self.assertRaises(quality.InvariantError) as cm:
            quality.check_price_invariants(leaked, cfg.splits)
        self.assertEqual(cm.exception.code, "I_NEAR_DUP_ACROSS_SPLITS")


class SamplingTests(TempDirTestCase):
    def make_items(self, n=200):
        rows = [
            ev(i, dt.datetime(2023, 5 + i % 6, 2), name=f"item {i} unique words here")
            for i in range(1, n + 1)
        ]
        items, _, _ = preprocess.build_price_items([self.shard("20230501/x.parquet", rows)])
        return items

    def test_hash_is_stable_across_processes(self):
        expected = preprocess.stable_unit_hash(42, "item", "12345")
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]);"
            "from src.data_pipeline.preprocess import stable_unit_hash;"
            "print(repr(stable_unit_hash(42, 'item', '12345')))"
        )
        ml_root = str(ML_ROOT)
        for seed in ("0", "123"):
            env = dict(os.environ, PYTHONHASHSEED=seed, PYTHONDONTWRITEBYTECODE="1")
            out = subprocess.run(
                [sys.executable, "-c", code, ml_root],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            ).stdout.strip()
            self.assertEqual(out, repr(expected))

    def test_nested_reproducible_samples(self):
        cfg = self.config()
        items = self.make_items()
        a, _, rec_a = split.split_items(
            items, cfg.splits, 42, {"dev": 10, "main": 30, "compare": 60}, 2, 50
        )
        b, _, rec_b = split.split_items(
            items, cfg.splits, 42, {"dev": 10, "main": 30, "compare": 60}, 2, 50
        )
        self.assertEqual(rec_a["sampling"], rec_b["sampling"])
        th = rec_a["sampling"]["thresholds"]
        dev = set(split.select_sample(a, th["dev"]["threshold"])["item_id"].to_pylist())
        main = set(split.select_sample(a, th["main"]["threshold"])["item_id"].to_pylist())
        self.assertEqual((len(dev), len(main)), (10, 30))
        self.assertLess(dev, main)
        c, _, rec_c = split.split_items(
            items, cfg.splits, 7, {"dev": 10, "main": 30, "compare": 60}, 2, 50
        )
        other = set(
            split.select_sample(c, rec_c["sampling"]["thresholds"]["dev"]["threshold"])[
                "item_id"
            ].to_pylist()
        )
        self.assertNotEqual(dev, other)

    def test_shortage_is_reported_not_filled(self):
        cfg = self.config()
        items = self.make_items(20)
        _, _, rec = split.split_items(
            items, cfg.splits, 42, {"dev": 10, "main": 50, "compare": 100}, 2, 50
        )
        th = rec["sampling"]["thresholds"]
        self.assertFalse(th["dev"]["insufficient"])
        self.assertTrue(th["main"]["insufficient"])
        self.assertEqual(th["main"]["available"], 20)

    def test_pre_dedup_view_includes_excluded_items(self):
        cfg = self.config()
        rows = [
            ev(1, dt.datetime(2023, 6, 1), name="same title words"),
            ev(2, dt.datetime(2023, 9, 2), name="same title words"),
            ev(3, dt.datetime(2023, 9, 3), name="another distinct title"),
        ]
        items, _, _ = preprocess.build_price_items([self.shard("20230501/x.parquet", rows)])
        marked, _, _ = split.split_items(
            items, cfg.splits, 42, {"dev": 5, "main": 5, "compare": 5}, 2, 50
        )
        after = split.select_sample(marked, 1.0)
        before = split.select_sample(marked, 1.0, after_near_dup=False)
        self.assertEqual((after.num_rows, before.num_rows), (2, 3))


class RecommendationTests(TempDirTestCase):
    KEY = b"k" * 32

    def build(self, shards, key=KEY, fraction=1.0):
        cfg = self.config()
        return preprocess.build_rec_events(
            [self.shard(label, rows) for label, rows in shards], key, 42, fraction, cfg.splits
        )

    def test_history_and_composite_keys(self):
        t = dt.datetime(2023, 5, 10, 12)
        rows = [
            # 同じ sequence_id / session_id を異なるユーザーが共有
            ev(1, t, user_id=11, sequence_id="S1", session_id="X1", sequence_length=3),
            ev(
                1,
                t + dt.timedelta(minutes=1),
                user_id=11,
                sequence_id="S1",
                session_id="X1",
                sequence_length=3,
                event_id="item_like",
            ),
            ev(
                2,
                t + dt.timedelta(minutes=2),
                user_id=11,
                sequence_id="S1",
                session_id="X1",
                sequence_length=3,
            ),
            ev(1, t, user_id=22, sequence_id="S1", session_id="X1", sequence_length=4),
            ev(
                3,
                t + dt.timedelta(minutes=5),
                user_id=22,
                sequence_id="S1",
                session_id="X1",
                sequence_length=4,
            ),
        ]
        events, stats = self.build([("20230501/000000000000.parquet", rows)])
        self.assertEqual(events.num_rows, 5)  # 同一商品の複数イベントを集約しない
        self.assertEqual(stats["sequences"], 2)
        self.assertEqual(stats["sessions"], 2)
        self.assertEqual(stats["sequences_partial"], 1)  # user 22: 観測 2 < 長さ 4
        self.assertNotIn("user_id", events.column_names)
        self.assertEqual(len(set(events["user_pseudo_id"].to_pylist())), 2)
        quality.check_rec_invariants(events, 5)
        with self.assertRaises(quality.InvariantError):
            quality.check_rec_invariants(events, 6)

    def test_sequence_split_across_shards_and_duplicates(self):
        t = dt.datetime(2023, 8, 31, 23, 50)
        a = ev(1, t, user_id=5, sequence_id="Q", sequence_length=2)
        b = ev(2, t + dt.timedelta(minutes=20), user_id=5, sequence_id="Q", sequence_length=2)
        events, stats = self.build(
            [
                ("20230801/000000000000.parquet", [a, a]),
                ("20230901/000000000000.parquet", [b, a]),
            ]
        )
        self.assertEqual(stats["duplicate_events_removed"], 2)
        self.assertEqual(events.num_rows, 2)
        self.assertEqual(stats["sequences_partial"], 0)
        self.assertEqual(events["period"].to_pylist(), ["train", "valid"])

    def test_invalid_rows_and_pseudonyms(self):
        t = dt.datetime(2023, 5, 10)
        rows = [
            ev(1, t, user_id=987654321),
            ev(2, t, user_id=None),
            ev(3, t, session_id=""),
            ev(4, t, event_id="bogus"),
        ]
        events, stats = self.build([("20230501/000000000000.parquet", rows)])
        self.assertEqual(stats["rows_invalid_key"], 3)
        self.assertNotIn("987654321", str(events.to_pylist()))
        other, _ = self.build([("20230501/000000000000.parquet", rows)], key=b"z" * 32)
        same, _ = self.build([("20230501/000000000000.parquet", rows)])
        self.assertEqual(events["user_pseudo_id"].to_pylist(), same["user_pseudo_id"].to_pylist())
        self.assertNotEqual(
            events["user_pseudo_id"].to_pylist(), other["user_pseudo_id"].to_pylist()
        )

    def test_sequence_fraction_keeps_whole_sequences(self):
        t = dt.datetime(2023, 5, 10)
        rows = [
            ev(i % 7 + 1, t + dt.timedelta(minutes=i), user_id=u, sequence_id=f"S{u % 3}")
            for u in range(40)
            for i in range(3)
        ]
        events, stats = self.build([("20230501/000000000000.parquet", rows)], fraction=0.5)
        counts = {}
        for r in events.select(["user_pseudo_id", "sequence_id"]).to_pylist():
            counts[(r["user_pseudo_id"], r["sequence_id"])] = (
                counts.get((r["user_pseudo_id"], r["sequence_id"]), 0) + 1
            )
        self.assertTrue(all(c == 3 for c in counts.values()))
        self.assertLess(len(counts), 40)
        self.assertGreater(len(counts), 0)

    def test_snapshot_as_of_excludes_future_updates(self):
        t = dt.datetime(2023, 9, 10, 12)
        rows = [
            ev(1, t - dt.timedelta(hours=2), brand_id=7),
            ev(1, t, brand_id=8),
            ev(1, t + dt.timedelta(seconds=1), brand_id=9),
            ev(2, t + dt.timedelta(hours=1), brand_id=7),
        ]
        events, _ = self.build([("20230901/000000000000.parquet", rows)])
        snap = preprocess.latest_snapshot_as_of(events, t.replace(tzinfo=UTC))
        self.assertEqual(snap["item_id"].to_pylist(), [1])
        self.assertEqual(snap["brand_id"].to_pylist(), [8])
        quality.check_candidates_as_of(snap, t.replace(tzinfo=UTC))
        with self.assertRaises(quality.InvariantError):
            quality.check_candidates_as_of(snap, t.replace(tzinfo=UTC) - dt.timedelta(seconds=1))


if __name__ == "__main__":
    unittest.main()
