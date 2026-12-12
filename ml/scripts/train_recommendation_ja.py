"""ML-02-B: 日本語商品情報（合成データ）による類似商品推薦の学習・評価.

EXP-C0-B（カテゴリ一致）/ EXP-C3（TF-IDF＋コサイン類似度）/ EXP-C4（TF-IDF＋[SVD]＋KMeans）を
同一の候補商品・クエリ・正解ラベルで比較する。モデル・クラスタ数は catalog_val で選び、
選んだ設定だけを catalog_test / new_test で 1 回評価する。

実行（リポジトリのルートで）:
  ml/.venv/bin/python ml/scripts/train_recommendation_ja.py
出力:
  ml/data/recommendation_ja/*.csv          合成データ（Git 管理外、seed から再生成可）
  ml/models/recommendation_ja/<version>/   学習済みバンドル（Git 管理外）
  ml/reports/ml02b_results.json            集計結果（Git 管理）
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
import tomllib
from dataclasses import asdict, replace
from pathlib import Path

ML_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ML_ROOT.parent
if str(ML_ROOT) not in sys.path:
    sys.path.insert(0, str(ML_ROOT))

import numpy as np  # noqa: E402
import sklearn  # noqa: E402
from sklearn.metrics import silhouette_score  # noqa: E402
from src.recommendation import synthetic_ja  # noqa: E402
from src.recommendation.evaluate import (  # noqa: E402
    Judge,
    evaluate,
    latency_ms,
    paired_bootstrap,
    per_type_precision,
    split_dataset,
)
from src.recommendation.model import RecConfig, Recommender  # noqa: E402

# 定性評価用のクエリ（新規出品を想定した自作テキスト。fit 対象外）
QUALITATIVE = [
    ("スノーボード", "BURTON スノーボード 板 154cm", "2シーズン使用。ワックス済み。",
     "アウトドア用品"),
    ("iPhone", "iPhone 13 128GB SIMフリー", "画面割れなし。バッテリー85%。", "スマートフォン"),
    ("表記揺れ（カタカナ）", "アイフォン 13 本体 ブラック", "初期化済みです。", "スマートフォン"),
    ("表記揺れ（全角）", "ｉＰｈｏｎｅ１３　手帳型ケース", "", "スマートフォン"),
    ("アクセサリー", "スノボ ビンディング M/L", "板は付属しません。", "アウトドア用品"),
    ("ゲーム本体", "ニンテンドースイッチ 本体 有機EL", "箱付き。", "ゲーム"),
    ("ゲーム周辺機器", "PS5 デュアルセンス コントローラー", "ドリフトなし。", "ゲーム"),
    ("PC", "マックブックエア M2 8GB", "充電器付き。", "PC・周辺機器"),
    ("家電", "ダイソン コードレス掃除機 V10", "", "家電"),
    ("家具", "在宅ワーク用 昇降デスク 幅120cm", "", "家具"),
    ("空入力", "", "", "日用品"),
    ("未知語のみ", "ｑｚｘｗ", "", "本"),
]


def load_config(path: Path) -> dict:
    with path.open("rb") as f:
        return tomllib.load(f)


def make_fn(model: Recommender, k: int, mode: str):
    if mode == "c0":
        return lambda q: model.category_baseline(q["category"], q["item_id"], k)
    return lambda q: model.recommend(q["name"], q["description"], q["category"], q["item_id"], k)


def eval_all(model, mode, queries, judge, ks):
    return {f"@{k}": evaluate(make_fn(model, k, mode), queries, judge, k) for k in ks}


def cluster_stats(model: Recommender, labels_by_id: dict, seed: int) -> dict:
    lab = model.labels
    sizes = np.bincount(lab, minlength=model.config.n_clusters)
    elig_sizes = np.bincount(lab[model.eligible], minlength=model.config.n_clusters)
    sil = float(silhouette_score(model.Z, lab, metric="cosine", random_state=seed))
    # 純度（分析用。正解ラベルは学習には使っていない）
    types = np.array([labels_by_id[i]["product_type"] for i in model.item_ids])
    purity = sum(np.unique(types[lab == c], return_counts=True)[1].max()
                 for c in range(len(sizes)) if sizes[c]) / len(lab)
    return {"silhouette_cosine": sil, "sizes": sizes.tolist(),
            "eligible_sizes": elig_sizes.tolist(),
            "size_min": int(sizes.min()), "size_max": int(sizes.max()),
            "size_median": float(np.median(sizes)), "type_purity": float(purity)}


def top_terms(model: Recommender, n_terms: int = 6) -> list[list[str]]:
    vocab = np.array(model.vectorizer.get_feature_names_out())
    centers = model.kmeans.cluster_centers_
    if model.svd is not None:
        centers = model.svd.inverse_transform(centers)
    return [[t.strip() for t in vocab[np.argsort(-c)[:n_terms]]] for c in centers]


def qualitative(model: Recommender, by_id: dict, labels_by_id: dict, k: int = 5) -> list[dict]:
    out = []
    for tag, name, desc, cat in QUALITATIVE:
        res = model.recommend(name, desc, cat, None, k)
        out.append({
            "case": tag, "query": f"{name} / {desc}".strip(" /"), "fallback": res.fallback,
            "cluster": res.cluster,
            "results": [{"name": by_id[i]["name"], "type": labels_by_id[i]["product_type"],
                         "score": round(s, 3)}
                        for i, s in zip(res.item_ids, res.scores, strict=True)],
        })
    return out


def failures(model, queries, judge, by_id, n=6, k=5) -> list[dict]:
    """test クエリで Precision@5 が低いもの（同一種類が 1 件以下）を列挙."""
    rows = []
    for q in queries:
        res = model.recommend(q["name"], q["description"], q["category"], q["item_id"], k)
        qt = judge.lab[q["item_id"]][0]
        hits = sum(1 for i in res.item_ids if judge.lab[i][0] == qt)
        if hits <= 1 and judge.ideal(q["item_id"])[0] >= k:
            rows.append({"query": q["name"], "desc_len": len(q["description"]), "type": qt,
                         "hits": hits, "results": [f'{by_id[i]["name"]} [{judge.lab[i][0]}]'
                                                   for i in res.item_ids]})
    return rows[:n]


def reproducible(cfg: RecConfig, catalog, queries) -> bool:
    a, b = Recommender(cfg).fit(catalog), Recommender(cfg).fit(list(reversed(catalog)))
    if a.model_version != b.model_version or not np.array_equal(a.labels, b.labels):
        return False
    for q in queries[:100]:
        ra = a.recommend(q["name"], q["description"], q["category"], q["item_id"], 10)
        rb = b.recommend(q["name"], q["description"], q["category"], q["item_id"], 10)
        if ra.item_ids != rb.item_ids:
            return False
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=str(ML_ROOT / "configs/recommendation/ml02b.toml"))
    ap.add_argument("--skip-large", action="store_true", help="N=10,000 の速度計測を省略")
    args = ap.parse_args(argv)
    conf = load_config(Path(args.config))
    seed = conf["seed"]
    ks = conf["eval"]["ks"]
    sel_k = conf["eval"]["selection_k"]
    sel_key = f"@{sel_k}"

    # ---- データ
    d = conf["data"]
    items, labels = synthetic_ja.generate(d["n_items"], d["seed"])
    split = split_dataset(items, labels, d["new_frac"], d["seed"])
    out_dir = REPO_ROOT / d["out_dir"]
    synthetic_ja.write_csv(out_dir / "items.csv", items, synthetic_ja.ITEM_FIELDS)
    synthetic_ja.write_csv(out_dir / "labels.csv", labels, synthetic_ja.LABEL_FIELDS)
    synthetic_ja.write_csv(out_dir / "splits.csv",
                           [{"item_id": k, "split": v} for k, v in sorted(split["role"].items())],
                           ["item_id", "split"])
    catalog = split["catalog"]
    by_id = {r["item_id"]: r for r in items}
    labels_by_id = {r["item_id"]: r for r in labels}
    judge = Judge(catalog, labels)
    data_summary = {
        "synthetic": True, "n_items": len(items), "n_catalog": len(catalog),
        "n_candidates_listed": len(judge.pool),
        "n_queries": {k: len(split[k])
                      for k in ("catalog_val", "catalog_test", "new_val", "new_test")},
        "n_categories": len({r["category"] for r in items}),
        "n_product_types": len({r["product_type"] for r in labels}),
        "n_related_groups": len({r["related_group"] for r in labels}),
        "status_counts": dict(sorted(_count(r["status"] for r in items).items())),
        "condition_counts": dict(sorted(_count(r["condition"] for r in items).items())),
        "category_counts": dict(sorted(_count(r["category"] for r in items).items())),
        "empty_description": sum(1 for r in items if not r["description"]),
        "brand_null": sum(1 for r in items if not r["brand"]),
        "mean_relevant_per_query": float(np.mean([judge.ideal(q["item_id"])[0] for q in catalog])),
    }
    print(f"[data] {json.dumps(data_summary['n_queries'])} candidates={len(judge.pool)}")

    val, test = split["catalog_val"], split["catalog_test"]
    results: dict = {"data": data_summary, "validation": {}, "test": {}}

    # ---- EXP-C0-B
    base_cfg = RecConfig(seed=seed)
    c0_model = Recommender(base_cfg).fit(catalog)
    results["validation"]["C0"] = {"label": "category_match(newest)",
                                   "catalog_val": eval_all(c0_model, "c0", val, judge, ks)}

    # ---- EXP-C3
    c3_rows = []
    for v in conf["c3"]:
        cfg = replace(base_cfg, **v)
        m = Recommender(cfg).fit(catalog)
        r = {"label": cfg.label(), "config": asdict(cfg), "n_features": int(m.X.shape[1]),
             "catalog_val": eval_all(m, "c3", val, judge, ks),
             "new_val": eval_all(m, "c3", split["new_val"], judge, ks)}
        c3_rows.append((r, cfg))
        print(f"[C3] {cfg.label():55s} ndcg@5={r['catalog_val'][sel_key]['ndcg']:.4f}")
    results["validation"]["C3"] = [r for r, _ in c3_rows]
    best_c3, best_c3_cfg = max(c3_rows, key=lambda rc: rc[0]["catalog_val"][sel_key]["ndcg"])
    c3_val_ndcg = best_c3["catalog_val"][sel_key]["ndcg"]

    # ---- EXP-C4
    c4 = conf["c4"]
    c4_rows = []
    for svd in c4["svd_components"]:
        for nc in c4["n_clusters"]:
            cfg = replace(best_c3_cfg, svd_components=svd or None, n_clusters=nc,
                          kmeans_n_init=c4["kmeans_n_init"],
                          max_neighbor_clusters=c4["max_neighbor_clusters"])
            m = Recommender(cfg).fit(catalog)
            ev = eval_all(m, "c4", val, judge, ks)
            st = cluster_stats(m, labels_by_id, seed)
            r = {"label": cfg.label(), "config": asdict(cfg), "catalog_val": ev,
                 "new_val": eval_all(m, "c4", split["new_val"], judge, ks), "clusters": st,
                 "shortage_rate@5": 1 - ev["@5"]["fallback_rate"].get("none", 0.0),
                 "relative_ndcg_drop@5": 1 - ev[sel_key]["ndcg"] / c3_val_ndcg}
            c4_rows.append((r, cfg))
            print(f"[C4] {cfg.label():55s} ndcg@5={ev[sel_key]['ndcg']:.4f} "
                  f"red={ev[sel_key]['reduction']:.3f} sil={st['silhouette_cosine']:.3f} "
                  f"short={r['shortage_rate@5']:.3f}")
    results["validation"]["C4"] = [r for r, _ in c4_rows]
    best_c4, best_c4_cfg = max(c4_rows, key=lambda rc: rc[0]["catalog_val"][sel_key]["ndcg"])
    e = conf["eval"]
    c4_ok = (best_c4["relative_ndcg_drop@5"] <= e["max_relative_ndcg_drop"]
             and best_c4["shortage_rate@5"] <= e["max_shortage_rate"])
    # 基準を満たす C4 のうち候補削減率が最大のもの（軽量化目的の候補）
    eligible_c4 = [rc for rc in c4_rows
                   if rc[0]["relative_ndcg_drop@5"] <= e["max_relative_ndcg_drop"]
                   and rc[0]["shortage_rate@5"] <= e["max_shortage_rate"]]
    results["selection"] = {
        "rule": "catalog_val NDCG@5 で最良の C3・C4 を選ぶ。C4 は C3 比の相対低下 ≤5% かつ"
                "クラスタ内候補不足率 ≤20% のときのみ採用候補",
        "best_c3": best_c3["label"], "best_c4": best_c4["label"],
        "best_c4_meets_criteria": c4_ok,
        "c4_meeting_criteria": [rc[0]["label"] for rc in eligible_c4],
    }
    print(f"[select] C3={best_c3['label']} C4={best_c4['label']} c4_ok={c4_ok}")

    # ---- Test（選択済みの設定のみ、1 回）
    final = {"C0": (base_cfg, "c0"), "C3": (best_c3_cfg, "c3"), "C4": (best_c4_cfg, "c4")}
    models = {}
    for name, (cfg, mode) in final.items():
        m = c0_model if mode == "c0" else Recommender(cfg).fit(catalog)
        models[name] = m
        results["test"][name] = {
            "label": "category_match(newest)" if mode == "c0" else cfg.label(),
            "catalog_test": eval_all(m, mode, test, judge, ks),
            "new_test": eval_all(m, mode, split["new_test"], judge, ks),
            "per_type_precision@5": per_type_precision(make_fn(m, 5, mode), test, judge, 5),
        }
        ct = results["test"][name]["catalog_test"]["@5"]
        print(f"[test] {name} P@5={ct['precision']:.4f} R@5={ct['recall']:.4f} "
              f"Hit@5={ct['hit']:.4f} NDCG@5={ct['ndcg']:.4f}")

    tq = {n: results["test"][n]["catalog_test"]["@5"]["_per_query_ndcg"] for n in final}
    results["test"]["paired_bootstrap_ndcg@5"] = {
        "C3_minus_C0": paired_bootstrap(tq["C0"], tq["C3"], 2000, seed),
        "C4_minus_C3": paired_bootstrap(tq["C3"], tq["C4"], 2000, seed),
    }
    print(f"[bootstrap] {results['test']['paired_bootstrap_ndcg@5']}")

    # ---- 処理時間・候補削減率・モデルサイズ（同一マシン・同一プロセスで計測）
    perf = {"environment": {"python": platform.python_version(), "sklearn": sklearn.__version__,
                            "machine": platform.machine(), "system": platform.system()}}
    reps = conf["latency"]["repeats"]
    for name, (_cfg, mode) in final.items():
        m = models[name]
        perf[f"N={int(m.eligible.sum())}:{name}"] = {
            "latency_ms@10": latency_ms(make_fn(m, 10, mode), test, reps),
            "sizes_bytes": m.component_sizes() if mode != "c0" else None,
        }
    if not args.skip_large:
        lat = conf["latency"]
        big_items, _ = synthetic_ja.generate(lat["large_n_items"], lat["large_seed"])
        rng = np.random.default_rng(lat["large_seed"])
        picks = rng.choice(len(big_items), lat["large_n_queries"], replace=False)
        qs = [big_items[i] for i in picks]
        for name, cfg in (("C3", best_c3_cfg), ("C4", best_c4_cfg)):
            m = Recommender(cfg).fit(big_items)
            fn = make_fn(m, 10, "tfidf")
            n_scored = [fn(q).n_scored for q in qs]
            perf[f"N={int(m.eligible.sum())}:{name}"] = {
                "latency_ms@10": latency_ms(fn, qs, reps),
                "mean_scored_candidates": float(np.mean(n_scored)),
                "sizes_bytes": m.component_sizes(), "n_features": int(m.X.shape[1]),
            }
            print(f"[large] {name} {perf[f'N={int(m.eligible.sum())}:{name}']['latency_ms@10']}")
    results["performance"] = perf

    # ---- 定性評価・失敗例・クラスタの代表 n-gram
    results["qualitative"] = {n: qualitative(models[n], by_id, labels_by_id) for n in ("C3", "C4")}
    results["failures_test"] = {n: failures(models[n], test, judge, by_id) for n in ("C3", "C4")}
    results["c4_cluster_top_terms"] = top_terms(models["C4"])

    # ---- 再現性
    results["reproducibility"] = {
        "C3": reproducible(best_c3_cfg, catalog, test),
        "C4": reproducible(best_c4_cfg, catalog, test),
    }
    print(f"[repro] {results['reproducibility']}")

    # ---- 保存（モデルは Git 管理外、集計値は Git 管理）
    model_root = REPO_ROOT / conf["output"]["model_dir"]
    saved = {}
    for name in ("C3", "C4"):
        path = models[name].save(model_root)
        reloaded = Recommender.load(path)
        q = test[0]
        same = (reloaded.recommend(q["name"], q["description"], q["category"], q["item_id"], 10)
                .item_ids == models[name].recommend(q["name"], q["description"], q["category"],
                                                    q["item_id"], 10).item_ids)
        saved[name] = {"model_version": models[name].model_version,
                       "reload_same_result": bool(same)}
    results["saved_models"] = saved
    out = REPO_ROOT / conf["output"]["results_json"]
    out.write_text(json.dumps(_round(results), ensure_ascii=False, indent=1) + "\n",
                   encoding="utf-8")
    print(f"[done] results -> {out.relative_to(REPO_ROOT)}")
    return 0


def _count(it):
    out: dict = {}
    for x in it:
        out[x] = out.get(x, 0) + 1
    return out


def _round(o):
    if isinstance(o, float):
        return round(o, 4)
    if isinstance(o, dict):
        return {k: _round(v) for k, v in o.items() if not str(k).startswith("_")}
    if isinstance(o, list | tuple):
        return [_round(v) for v in o]
    return o


if __name__ == "__main__":
    raise SystemExit(main())
