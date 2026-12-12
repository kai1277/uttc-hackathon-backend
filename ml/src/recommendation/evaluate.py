"""推薦評価: データ分割・正解ラベル・ランキング指標・処理時間.

正解ラベル（合成データ生成時に付与。学習特徴量には含めない）:
- 関連（binary）: クエリと同じ product_type
  （商品種類。例: スノーボード板、スマートフォン本体、スマホケース）
- 段階的な関連度（NDCG 用 gain）: 同じ product_type = 2、同じ related_group（用途が近い別種類。
  例: スノーボード板とビンディング、スマホ本体とケース）= 1、それ以外 = 0
同じ大カテゴリであることだけでは関連とみなさない。
"""

from __future__ import annotations

import math
import random
import statistics
import time
from collections import Counter, defaultdict
from collections.abc import Callable

from .model import ELIGIBLE_STATUS, RecResult


def split_dataset(items: list[dict], labels: list[dict], new_frac: float, seed: int) -> dict:
    """product_type で層化して分割する.

    - catalog: 学習（fit）対象かつ推薦候補のプール（候補は status=listed のみ）
    - new: fit に含めない新規商品（学習済みモデルで transform・predict してクエリにする）
    - クエリ: catalog / new をそれぞれ val・test に半分ずつ（val でモデル選択、test は最終評価）
    """
    rng = random.Random(seed)
    lab = {r["item_id"]: r for r in labels}
    by_type: dict[str, list[str]] = defaultdict(list)
    for it in sorted(items, key=lambda r: r["item_id"]):
        by_type[lab[it["item_id"]]["product_type"]].append(it["item_id"])
    role: dict[str, str] = {}
    for t in sorted(by_type):
        ids = by_type[t]
        rng.shuffle(ids)
        n_new = max(1, round(len(ids) * new_frac))
        new, cat = ids[:n_new], ids[n_new:]
        for j, iid in enumerate(cat):
            role[iid] = "catalog_val" if j % 2 == 0 else "catalog_test"
        for j, iid in enumerate(new):
            role[iid] = "new_val" if j % 2 == 0 else "new_test"
    by_id = {r["item_id"]: r for r in items}
    out = {k: [] for k in ("catalog_val", "catalog_test", "new_val", "new_test")}
    for iid in sorted(role):
        out[role[iid]].append(by_id[iid])
    out["catalog"] = out["catalog_val"] + out["catalog_test"]
    out["role"] = role
    return out


class Judge:
    """共通の候補商品（catalog の listed）と正解ラベルに基づく関連度判定."""

    def __init__(self, catalog: list[dict], labels: list[dict]):
        self.lab = {r["item_id"]: (r["product_type"], r["related_group"]) for r in labels}
        self.cat = {r["item_id"]: r["category"] for r in catalog}
        self.pool = [r["item_id"] for r in catalog if r["status"] == ELIGIBLE_STATUS]
        self.pool_set = set(self.pool)
        self.type_count = Counter(self.lab[i][0] for i in self.pool)
        self.group_count = Counter(self.lab[i][1] for i in self.pool)

    def gain(self, q_id: str, c_id: str) -> int:
        qt, qg = self.lab[q_id]
        ct, cg = self.lab[c_id]
        return 2 if ct == qt else (1 if cg == qg else 0)

    def ideal(self, q_id: str) -> tuple[int, int, int]:
        """プール内（自分を除く）の (gain2 件数, gain1 件数, プール件数)."""
        qt, qg = self.lab[q_id]
        own = q_id in self.pool_set
        n2 = self.type_count[qt] - (1 if own else 0)
        n1 = self.group_count[qg] - self.type_count[qt]
        return n2, n1, len(self.pool) - (1 if own else 0)


def _dcg(gains: list[int]) -> float:
    return sum((2**g - 1) / math.log2(r + 2) for r, g in enumerate(gains))


def evaluate(rec_fn: Callable[[dict], RecResult], queries: list[dict], judge: Judge, k: int,
             category_of: dict[str, str] | None = None) -> dict:
    """各クエリに rec_fn を適用し、指標をクエリ平均で返す（関連商品がプールにないクエリは除外）."""
    category_of = category_of or {}
    acc = defaultdict(list)
    fallback = Counter()
    n_skipped = 0
    for q in queries:
        res = rec_fn(q)
        ids = res.item_ids[:k]
        assert q["item_id"] not in ids, "self recommended"
        assert all(i in judge.pool_set for i in ids), "non-listed item recommended"
        fallback[res.fallback] += 1
        n2, n1, n_pool = judge.ideal(q["item_id"])
        acc["reduction"].append(1 - res.n_scored / n_pool if res.fallback != "category" else 0.0)
        if n2 == 0:
            n_skipped += 1
            continue
        gains = [judge.gain(q["item_id"], i) for i in ids]
        hits = sum(1 for g in gains if g == 2)
        acc["precision"].append(hits / k)
        acc["recall"].append(hits / n2)
        acc["hit"].append(1.0 if hits else 0.0)
        ideal = ([2] * n2 + [1] * n1)[:k]
        acc["ndcg"].append(_dcg(gains) / _dcg(ideal))
        acc["related"].append(sum(1 for g in gains if g >= 1) / k)
        acc["same_category"].append(
            sum(1 for i in ids if judge.cat.get(i) == q["category"]) / k)
    n = len(queries)
    out = {m: statistics.fmean(v) for m, v in acc.items()}
    out.update({
        "n_queries": n, "n_skipped_no_relevant": n_skipped,
        "fallback_rate": {f: c / n for f, c in sorted(fallback.items())},
        "_per_query_ndcg": acc["ndcg"],  # 対応のあるブートストラップ用（JSON には出力しない）
    })
    return out


def paired_bootstrap(a: list[float], b: list[float], n_boot: int, seed: int) -> dict:
    """同一クエリ集合での平均差（b − a）の 95% ブートストラップ信頼区間."""
    rng = random.Random(seed)
    n = len(a)
    diffs = [y - x for x, y in zip(a, b, strict=True)]
    boots = sorted(statistics.fmean(diffs[rng.randrange(n)] for _ in range(n))
                   for _ in range(n_boot))
    return {"mean_diff": statistics.fmean(diffs), "ci95": [boots[int(n_boot * 0.025)],
                                                         boots[int(n_boot * 0.975) - 1]],
            "n_boot": n_boot}


def per_type_precision(rec_fn, queries, judge: Judge, k: int) -> dict[str, float]:
    acc = defaultdict(list)
    for q in queries:
        ids = rec_fn(q).item_ids[:k]
        qt = judge.lab[q["item_id"]][0]
        acc[qt].append(sum(1 for i in ids if judge.lab[i][0] == qt) / k)
    return {t: statistics.fmean(v) for t, v in sorted(acc.items())}


def latency_ms(rec_fn, queries: list[dict], repeats: int = 3, warmup: int = 20) -> dict:
    """1 クエリあたりの推薦処理時間（ベクトル化〜並べ替え）の p50 / p95 / 平均（ms）."""
    for q in queries[:warmup]:
        rec_fn(q)
    times = []
    for _ in range(repeats):
        for q in queries:
            t0 = time.perf_counter()
            rec_fn(q)
            times.append((time.perf_counter() - t0) * 1000)
    times.sort()
    return {"p50": times[len(times) // 2], "p95": times[int(len(times) * 0.95)],
            "mean": statistics.fmean(times), "n": len(times)}
