"""データ品質検証と価格予測用データ（最早観測価格）の回帰テスト（合成データのみ）."""

from __future__ import annotations

import datetime as dt
import unittest

import pyarrow as pa
import pyarrow.compute as pc
from src.data_pipeline import preprocess, quality, schema
from src.data_pipeline.synthetic import ARROW_SCHEMA

from .helpers import TempDirTestCase, block_network, make_event, unblock_network

UTC = dt.UTC
T0 = dt.datetime(2023, 5, 10, 12, 0, 0)


def setUpModule():  # noqa: N802
    block_network()


def tearDownModule():  # noqa: N802
    unblock_network()


def ev(item_id: int, minutes: int = 0, **over):
    over.setdefault("stime", T0 + dt.timedelta(minutes=minutes))
    return make_event(item_id=item_id, **over)


class SchemaAndQualityTests(TempDirTestCase):
    def test_missing_required_column(self):
        sch = ARROW_SCHEMA.remove(ARROW_SCHEMA.get_field_index("price"))
        rows = [{k: v for k, v in ev(1).items() if k != "price"}]
        _, path = self.shard("20230501/000000000000.parquet", rows, schema=sch)
        with self.assertRaises(schema.SchemaError) as cm:
            quality.read_shard(path, schema.PRICE_READ_COLUMNS)
        self.assertEqual(cm.exception.code, "S_MISSING_COLUMNS")
        self.assertEqual(cm.exception.columns, ("price",))

    def test_wrong_type(self):
        idx = ARROW_SCHEMA.get_field_index("price")
        sch = ARROW_SCHEMA.set(idx, pa.field("price", pa.string()))
        _, path = self.shard("20230501/000000000000.parquet", [ev(1, price="10")], schema=sch)
        with self.assertRaises(schema.SchemaError) as cm:
            quality.read_shard(path, schema.PRICE_READ_COLUMNS)
        self.assertEqual(cm.exception.code, "S_TYPE_MISMATCH")

    def test_unreadable_file(self):
        path = self.root / "raw" / "20230501" / "000000000000.parquet"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"not a parquet file")
        with self.assertRaises(schema.SchemaError) as cm:
            quality.read_shard(path, ("item_id",))
        self.assertEqual(cm.exception.code, "S_UNREADABLE")

    def test_price_and_time_anomalies_are_counted(self):
        rows = [
            ev(1, price=float("nan")),
            ev(2, price=float("inf")),
            ev(3, price=None),
            ev(4, price=0.0),
            ev(5, price=-1.0),
            ev(6, price=12.5),
            ev(7, stime=None),
            ev(8, stime=dt.datetime(2023, 4, 30, 23, 59, 59)),
            ev(9, stime=dt.datetime(2023, 11, 1)),
            ev(None, name=""),
            ev(11, event_id="unknown_event", brand_id=0, brand_name="x"),
            ev(12, item_condition_id=9),
        ]
        cfg = self.config()
        label, path = self.shard("20230501/000000000000.parquet", rows)
        report = quality.quality_report([path], cfg.splits, [label])
        self.assertEqual(report["rows"], 12)
        p = report["price"]
        self.assertEqual((p["nan"], p["inf"], p["null"], p["nonpositive"]), (1, 1, 1, 2))
        self.assertEqual(p["valid"], 7)
        self.assertEqual(report["stime"], {"null": 1, "before_period": 1, "after_period": 1})
        self.assertEqual(report["item_id"]["null"], 1)
        self.assertEqual(report["empty_string_counts"]["name"], 1)
        self.assertEqual(report["event_id_unknown"], 1)
        self.assertEqual(report["consistency"]["brand_id_zero_brand_name_present"], 1)
        self.assertEqual(report["item_condition_id_counts"]["other"], 1)
        text = str(report)
        self.assertNotIn("SYN-SESSION", text)
        self.assertNotIn("synthetic widget", text)

    def test_duplicate_events_and_mapping_conflicts(self):
        rows = [ev(1), ev(1), ev(2, c1_id=11, c0_id=1), ev(3, c1_id=11, c0_id=2)]
        cfg = self.config()
        label, path = self.shard("20230501/000000000000.parquet", rows)
        report = quality.quality_report([path], cfg.splits, [label])
        self.assertEqual(report["duplicate_events"], 1)
        self.assertEqual(report["mapping_conflicts"]["c1_id_with_multiple_c0_id"], 1)

    def test_empty_data(self):
        cfg = self.config()
        label, path = self.shard("20230501/000000000000.parquet", [])
        report = quality.quality_report([path], cfg.splits, [label])
        self.assertEqual(report["rows"], 0)
        with self.assertRaises(schema.SchemaError):
            quality.quality_report([], cfg.splits, [])
        items, excluded, stats = preprocess.build_price_items([(label, path)])
        self.assertEqual((items.num_rows, excluded.num_rows, stats["items_output"]), (0, 0, 0))

    def test_timezone_aware_stime_is_converted_to_utc(self):
        tz = dt.timezone(dt.timedelta(hours=9))
        idx = ARROW_SCHEMA.get_field_index("stime")
        sch = ARROW_SCHEMA.set(idx, pa.field("stime", pa.timestamp("us", tz="Asia/Tokyo")))
        rows = [ev(1, stime=dt.datetime(2023, 9, 1, 8, 59, 59, tzinfo=tz))]
        _, path = self.shard("20230901/000000000000.parquet", rows, schema=sch)
        t = quality.read_shard(path, ("stime",))
        self.assertEqual(t.schema.field("stime").type, pa.timestamp("us", tz="UTC"))
        self.assertEqual(t["stime"][0].as_py(), dt.datetime(2023, 8, 31, 23, 59, 59, tzinfo=UTC))


class PriceItemTests(TempDirTestCase):
    def build(self, shards):
        return preprocess.build_price_items([self.shard(label, rows) for label, rows in shards])

    def test_earliest_observed_price_from_multiple_events(self):
        items, _, stats = self.build(
            [
                (
                    "20230501/000000000000.parquet",
                    [ev(1, 30, price=20.0), ev(1, 0, price=15.0), ev(1, 60, price=25.0)],
                )
            ]
        )
        self.assertEqual(items.num_rows, 1)
        self.assertEqual(items["label_price"][0].as_py(), 15.0)
        self.assertEqual(items["first_seen_utc"][0].as_py(), T0.replace(tzinfo=UTC))
        self.assertEqual(items["n_rows_total"][0].as_py(), 3)
        self.assertEqual(stats["items_with_multiple_events"], 1)

    def test_same_item_across_shards_uses_global_earliest(self):
        # 早い観測はソート順で後のシャード（6 月）ではなく 5 月側にあるとは限らない
        items, _, _ = self.build(
            [
                ("20230501/000000000000.parquet", [ev(1, 60 * 24 * 5, price=50.0)]),
                ("20230601/000000000001.parquet", [ev(1, -60 * 24 * 3, price=40.0)]),
                ("20230701/000000000000.parquet", [ev(1, 60 * 24 * 60, price=99.0)]),
            ]
        )
        self.assertEqual(items["label_price"][0].as_py(), 40.0)
        self.assertEqual(items["source_file"][0].as_py(), "20230601/000000000001.parquet")
        self.assertEqual(items["n_rows_total"][0].as_py(), 3)

    def test_invalid_earliest_price_is_not_replaced_by_later_price(self):
        for bad in (float("nan"), float("inf"), None, 0.0, -3.0):
            with self.subTest(bad=bad):
                items, excluded, stats = self.build(
                    [
                        (
                            "20230501/000000000000.parquet",
                            [ev(1, 0, price=bad), ev(1, 10, price=30.0), ev(2, 0, price=8.0)],
                        )
                    ]
                )
                self.assertEqual(items["item_id"].to_pylist(), [2])
                self.assertEqual(
                    excluded.to_pylist(), [{"item_id": 1, "reason": "earliest_price_invalid"}]
                )
                self.assertEqual(stats["earliest_price_invalid"], 1)

    def test_price_conflict_at_min_time_is_excluded(self):
        items, excluded, stats = self.build(
            [
                ("20230501/000000000000.parquet", [ev(1, 0, price=10.0)]),
                ("20230501/000000000001.parquet", [ev(1, 0, price=12.0), ev(2, 0)]),
            ]
        )
        self.assertEqual(items["item_id"].to_pylist(), [2])
        self.assertEqual(excluded["reason"].to_pylist(), ["earliest_price_conflict"])
        self.assertEqual(stats["earliest_price_conflict"], 1)

    def test_attribute_conflict_rule_is_order_independent(self):
        a = ev(1, 0, brand_id=9, brand_name="B9", event_id="item_like")
        b = ev(1, 0, brand_id=7, brand_name="B7")
        results = []
        for order in ([a, b], [b, a]):
            for labels in (
                ("20230501/000000000000.parquet", "20230501/000000000001.parquet"),
                ("20230501/000000000001.parquet", "20230501/000000000000.parquet"),
            ):
                self.tearDown()
                self.setUp()
                items, _, stats = self.build([(labels[0], [order[0]]), (labels[1], [order[1]])])
                results.append(
                    items.select(["brand_id", "brand_name", "attr_conflict"]).to_pylist()
                )
                self.assertEqual(stats["attr_conflict"], 1)
        self.assertEqual(len({str(r) for r in results}), 1)
        # brand_id は ML-00 の属性 JSON 順で比較され、7 < 9 の行が採用される
        self.assertEqual(results[0][0]["brand_id"], 7)
        self.assertTrue(results[0][0]["attr_conflict"])

    def test_identical_rows_are_not_a_conflict(self):
        items, _, stats = self.build(
            [
                (
                    "20230501/000000000000.parquet",
                    [ev(1, 0, event_id="item_view"), ev(1, 0, event_id="item_like")],
                )
            ]
        )
        self.assertFalse(items["attr_conflict"][0].as_py())
        self.assertEqual(stats["attr_conflict"], 0)

    def test_future_attribute_updates_are_not_used(self):
        items, _, _ = self.build(
            [
                (
                    "20230501/000000000000.parquet",
                    [
                        ev(1, 0, brand_id=7, name="old title", c2_id=111),
                        ev(1, 99, brand_id=8, name="new title", c2_id=222, price=10.0),
                    ],
                )
            ]
        )
        row = items.to_pylist()[0]
        self.assertEqual((row["brand_id"], row["name"], row["c2_id"]), (7, "old title", 111))

    def test_null_stime_or_item_id(self):
        items, excluded, stats = self.build(
            [
                (
                    "20230501/000000000000.parquet",
                    [ev(1, 10), ev(1, stime=None), ev(None, 0), ev(2, 0)],
                )
            ]
        )
        self.assertEqual(items["item_id"].to_pylist(), [2])
        self.assertEqual(excluded["reason"].to_pylist(), ["stime_null_rows_present"])
        self.assertEqual(stats["rows_item_id_null"], 1)

    def test_provenance_check_and_tamper_detection(self):
        shards = [
            self.shard("20230501/000000000000.parquet", [ev(1, 5), ev(2, 0), ev(1, 0, price=9.0)]),
            self.shard("20230601/000000000000.parquet", [ev(3, 0)]),
        ]
        items, _, _ = preprocess.build_price_items(shards)
        self.assertEqual(quality.verify_label_provenance(items, dict(shards)), 3)
        tampered = items.set_column(
            items.schema.get_field_index("label_price"),
            "label_price",
            pc.add(items["label_price"], 1.0),
        )
        with self.assertRaises(quality.InvariantError) as cm:
            quality.verify_label_provenance(tampered, dict(shards))
        self.assertEqual(cm.exception.code, "I_LABEL_ATTR_PROVENANCE")

    def test_feature_columns_exclude_ids_and_logs(self):
        items, _, _ = self.build([("20230501/000000000000.parquet", [ev(1)])])
        feats = schema.feature_columns(items.column_names)
        for col in ("item_id", "label_price", "first_seen_utc", "product_id", "source_file"):
            self.assertNotIn(col, feats)
        self.assertNotIn("user_id", items.column_names)
        self.assertNotIn("session_id", items.column_names)
        schema.assert_no_leaky_features(feats)
        for leaky in (["user_id"], ["name", "item_id"], ["event_id"], ["sequence_length"]):
            with self.subTest(leaky=leaky), self.assertRaises(schema.SchemaError):
                schema.assert_no_leaky_features(leaky)


if __name__ == "__main__":
    unittest.main()
