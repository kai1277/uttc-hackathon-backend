"""テキスト正規化・学習と推論・推薦順位・除外・空入力・フォールバック・再現性の回帰テスト."""

from __future__ import annotations

import random
import tempfile
import unittest
from dataclasses import replace

import numpy as np
from src.recommendation import synthetic_ja
from src.recommendation.evaluate import Judge, evaluate
from src.recommendation.model import RecConfig, Recommender, RecResult
from src.recommendation.text import build_text, normalize_text

ITEMS, LABELS = synthetic_ja.generate(300, seed=1)
CFG = RecConfig(ngram_max=3, svd_components=20, n_clusters=10, kmeans_n_init=2, seed=0)


def _item(iid, name, desc="", status="listed", category="スマートフォン",
          created="2026-12-01T00:00:00Z"):
    return {"item_id": iid, "name": name, "description": desc, "category": category,
            "status": status, "created_at": created}


TOY = [
    _item("a1", "iPhone 13 128GB SIMフリー"),
    _item("a2", "iPhone 13 128GB SIMフリー"),          # a1 と同文（同点は item_id 昇順）
    _item("a3", "iPhone 13 128GB SIMフリー", status="sold"),  # 販売終了: 推薦しない
    _item("a4", "iPhone 13 256GB ブラック"),
    _item("b1", "スノーボード 板 152cm", category="アウトドア用品"),
    _item("b2", "スノーボード ビンディング M", category="アウトドア用品"),
    _item("b3", "スノーボード ブーツ 27cm", category="アウトドア用品", status="withdrawn"),
    _item("c1", "炊飯器 5.5合", category="家電", created="2026-12-05T00:00:00Z"),
    _item("c2", "電子レンジ 18L", category="家電", created="2026-12-03T00:00:00Z"),
]
TOY_CFG = RecConfig(ngram_max=3, min_df=1)


class TextTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_text("ｉＰｈｏｎｅ１３　１２８ＧＢ"), "iphone13 128gb")
        self.assertEqual(normalize_text("  Nike\n\tエアフォース1  26.5cm "),
                         "nike エアフォース1 26.5cm")
        self.assertEqual(normalize_text("ｽﾉｰﾎﾞｰﾄﾞ"), "スノーボード")  # 半角カナ → 全角
        self.assertEqual(normalize_text(None), "")

    def test_build_text_keeps_brand_model_size(self):
        t = build_text("BURTON Custom 154cm", "S/M サイズ。")
        for token in ("burton", "custom", "154cm", "s/m"):
            self.assertIn(token, t)
        self.assertEqual(build_text("", "説明のみ"), "説明のみ")
        self.assertEqual(build_text(None, None), "")


class FitPredictTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = Recommender(CFG).fit(ITEMS)

    def test_fit_shapes_and_consistency(self):
        m = self.m
        self.assertEqual(m.X.shape[0], len(ITEMS))
        self.assertEqual(m.kmeans.cluster_centers_.shape, (10, 20))
        m.check_consistency()

    def test_new_item_transform_predict(self):
        x = self.m.transform("SALOMON スノーボード 板 155cm", "新規出品")
        self.assertGreater(x.nnz, 0)
        c = self.m.predict_cluster(x)
        self.assertIn(c, range(10))
        res = self.m.recommend("SALOMON スノーボード 板 155cm", "新規出品", "アウトドア用品",
                               None, 5)
        self.assertEqual(len(res.item_ids), 5)
        self.assertEqual(res.cluster, c)

    def test_mixed_feature_space_rejected(self):
        other = Recommender(replace(CFG, ngram_max=2)).fit(ITEMS)
        m = Recommender(CFG).fit(ITEMS)
        m.svd = other.svd  # 別の語彙で学習した SVD
        with self.assertRaises(ValueError):
            m.check_consistency()

    def test_save_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.m.save(d)
            loaded = Recommender.load(path)
        q = ITEMS[0]
        a = self.m.recommend(q["name"], q["description"], q["category"], q["item_id"], 10)
        b = loaded.recommend(q["name"], q["description"], q["category"], q["item_id"], 10)
        self.assertEqual(a.item_ids, b.item_ids)
        self.assertEqual(loaded.model_version, self.m.model_version)


class RankingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = Recommender(TOY_CFG).fit(TOY)

    def test_order_self_and_status_exclusion(self):
        res = self.m.recommend("iPhone 13 128GB SIMフリー", "", "スマートフォン", "a1", 5)
        self.assertNotIn("a1", res.item_ids)          # 自分自身
        self.assertNotIn("a3", res.item_ids)          # sold
        self.assertNotIn("b3", res.item_ids)          # withdrawn
        self.assertEqual(res.item_ids[:2], ["a2", "a4"])
        self.assertEqual(res.scores, sorted(res.scores, reverse=True))

    def test_tie_broken_by_item_id(self):
        res = self.m.recommend("iPhone 13 128GB SIMフリー", "", None, None, 2)
        self.assertEqual(res.item_ids, ["a1", "a2"])  # 同点（同文）は item_id 昇順
        self.assertAlmostEqual(res.scores[0], res.scores[1], places=6)

    def test_empty_and_unknown_input_fallback_to_category(self):
        for name in ("", "   ", "ｑｚｘｗ"):
            res = self.m.recommend(name, "", "家電", "c1", 3)
            self.assertEqual(res.fallback, "category")
            self.assertEqual(res.item_ids[0], "c2")  # 同一カテゴリ（自分を除く）が先頭
            self.assertNotIn("c1", res.item_ids)
            self.assertEqual(len(res.item_ids), 3)  # 不足分は他カテゴリの新着で補完
        res = self.m.recommend("", None, None, None, 3)
        self.assertEqual(res.item_ids[0], "c1")  # カテゴリ不明は全体の新着順

    def test_cluster_shortage_falls_back(self):
        m = Recommender(replace(TOY_CFG, n_clusters=4, kmeans_n_init=2)).fit(TOY)
        n_eligible = int(m.eligible.sum())
        res = m.recommend("スノーボード 板 152cm", "", None, "b1", n_eligible - 1)
        self.assertIn(res.fallback, ("neighbor_cluster", "global"))
        self.assertEqual(len(res.item_ids), n_eligible - 1)
        self.assertEqual(len(set(res.item_ids)), len(res.item_ids))
        self.assertNotIn("b1", res.item_ids)


class ReproducibilityTest(unittest.TestCase):
    def test_same_seed_same_result_regardless_of_input_order(self):
        shuffled = ITEMS[:]
        random.Random(3).shuffle(shuffled)
        a, b = Recommender(CFG).fit(ITEMS), Recommender(CFG).fit(shuffled)
        self.assertEqual(a.model_version, b.model_version)
        self.assertTrue(np.array_equal(a.labels, b.labels))
        for q in ITEMS[:20]:
            ra = a.recommend(q["name"], q["description"], q["category"], q["item_id"], 10)
            rb = b.recommend(q["name"], q["description"], q["category"], q["item_id"], 10)
            self.assertEqual(ra.item_ids, rb.item_ids)

    def test_synthetic_generation_deterministic(self):
        self.assertEqual(synthetic_ja.generate(50, 9), synthetic_ja.generate(50, 9))
        self.assertNotIn("product_type", ITEMS[0])  # 正解ラベルは特徴量側に含めない


class MetricsTest(unittest.TestCase):
    def test_precision_recall_ndcg(self):
        catalog = [_item("q", "x"), _item("r1", "x"), _item("r2", "x"), _item("g1", "x"),
                   _item("n1", "x")]
        labels = [{"item_id": "q", "product_type": "t", "related_group": "g"},
                  {"item_id": "r1", "product_type": "t", "related_group": "g"},
                  {"item_id": "r2", "product_type": "t", "related_group": "g"},
                  {"item_id": "g1", "product_type": "u", "related_group": "g"},
                  {"item_id": "n1", "product_type": "v", "related_group": "h"}]
        judge = Judge(catalog, labels)

        def fn(_q):
            return RecResult(["r1", "n1", "g1", "r2"], [0.0] * 4, "none", 4)

        out = evaluate(fn, [catalog[0]], judge, 2)
        self.assertAlmostEqual(out["precision"], 0.5)
        self.assertAlmostEqual(out["recall"], 0.5)
        self.assertAlmostEqual(out["hit"], 1.0)
        ideal = 3 + 3 / np.log2(3)
        self.assertAlmostEqual(out["ndcg"], 3 / ideal)


if __name__ == "__main__":
    unittest.main()
