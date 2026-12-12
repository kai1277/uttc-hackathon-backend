"""TF-IDF（文字 n-gram）＋任意の TruncatedSVD＋任意の KMeans による類似商品推薦.

- 学習（fit）はオフラインで 1 回。推論（recommend）は学習済みの vectorizer / SVD / KMeans で
  transform・predict するだけで、リクエストごとに再学習しない。
- 推薦対象は status == "listed"（販売中・公開中）の商品のみ。自分自身は推薦しない。
- 推薦順位はコサイン類似度（L2 正規化済み TF-IDF の内積）の降順、同点は item_id の昇順（決定的）。
- KMeans 使用時は同一クラスタの候補から推薦し、候補が k 件未満なら重心が近いクラスタへ拡張、
  それでも不足すれば全件検索にフォールバックする。
- 入力の TF-IDF がゼロベクトル（空文字・全 n-gram が語彙外）、または語彙に一致した n-gram が
  単語境界の n-gram（空白を含むもの）だけの場合（例: 未知のアルファベット列）は、カテゴリ一致
  （新着順）にフォールバックする。
- vectorizer・SVD・KMeans・候補ベクトルは 1 つの `model_version` で束ね、特徴空間の次元が
  一致しない組み合わせは読み込み時に拒否する（TF-IDF を再学習したら全て再生成する）。
"""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

import joblib
import numpy as np
import sklearn
from sklearn.cluster import KMeans
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import normalize

from .text import build_text

ELIGIBLE_STATUS = "listed"


@dataclass(frozen=True)
class RecConfig:
    analyzer: str = "char_wb"
    ngram_min: int = 2
    ngram_max: int = 4
    min_df: int = 2
    max_df: float = 1.0
    sublinear_tf: bool = True
    name_repeat: int = 1  # 商品名を繰り返して結合する回数（説明文に対する商品名の重み付け）
    # 空白を含まない一致 n-gram がこれ未満ならカテゴリ一致へフォールバック
    min_content_ngrams: int = 1
    svd_components: int | None = None
    n_clusters: int | None = None
    kmeans_n_init: int = 10
    # 同一クラスタで不足時に追加で調べる近傍クラスタ数（その後は全件）
    max_neighbor_clusters: int = 3
    seed: int = 42

    def label(self) -> str:
        s = f"tfidf[{self.analyzer},{self.ngram_min}-{self.ngram_max},min_df={self.min_df}"
        s += f",max_df={self.max_df}"
        if self.name_repeat > 1:
            s += f",name×{self.name_repeat}"
        s += "]"
        if self.svd_components:
            s += f"+svd{self.svd_components}"
        if self.n_clusters:
            s += f"+kmeans{self.n_clusters}"
        return s


@dataclass
class RecResult:
    item_ids: list[str]
    scores: list[float]
    fallback: str  # none / neighbor_cluster / global / category
    n_scored: int  # 類似度を計算した候補数（候補削減率の算出用）
    cluster: int | None = None
    extra: dict = field(default_factory=dict)


class Recommender:
    def __init__(self, config: RecConfig):
        self.config = config
        self.vectorizer: TfidfVectorizer | None = None
        self.svd: TruncatedSVD | None = None
        self.kmeans: KMeans | None = None
        self.model_version = ""

    # ------------------------------------------------------------------ fit
    def fit(self, items: list[dict]) -> Recommender:
        """学習（オフライン）。items は API 相当の辞書（name, description, category, status, ...）.

        正解ラベル（product_type 等）は受け取らない。特徴量は商品名・説明文のテキストのみ。
        """
        if not items:
            raise ValueError("no items to fit")
        c = self.config
        # index 順 = item_id 順（同点処理を決定的にする）
        items = sorted(items, key=lambda r: r["item_id"])
        texts = [self._text(r.get("name"), r.get("description")) for r in items]
        self.vectorizer = TfidfVectorizer(
            analyzer=c.analyzer, ngram_range=(c.ngram_min, c.ngram_max), min_df=c.min_df,
            max_df=c.max_df, sublinear_tf=c.sublinear_tf, lowercase=False, dtype=np.float32,
        )
        X = self.vectorizer.fit_transform(texts).tocsr()
        self.vectorizer.stop_words_ = None  # 除外語の集合は推論に不要で大きいため保存しない
        if c.svd_components:
            self.svd = TruncatedSVD(n_components=c.svd_components, random_state=c.seed)
            self.svd.fit(X)
        Z = self._to_cluster_space(X)
        if c.n_clusters:
            self.kmeans = KMeans(n_clusters=c.n_clusters, n_init=c.kmeans_n_init,
                                 random_state=c.seed)
            self.kmeans.fit(Z)
            self.labels = self.kmeans.predict(Z)
        else:
            self.labels = np.zeros(X.shape[0], dtype=np.int32)

        self.item_ids = np.array([r["item_id"] for r in items])
        self.categories = np.array([r.get("category") or "" for r in items])
        self.created_at = np.array([r.get("created_at") or "" for r in items])
        self.eligible = np.array([r.get("status") == ELIGIBLE_STATUS for r in items])
        self.X = X
        self.Z = Z
        self._build_index()
        h = hashlib.sha256()
        h.update(json.dumps(asdict(c), sort_keys=True).encode())
        h.update("\n".join(self.item_ids.tolist()).encode())
        h.update(str(X.shape).encode())
        self.model_version = h.hexdigest()[:12]
        return self

    def _text(self, name, description) -> str:
        return build_text(" ".join([name or ""] * self.config.name_repeat), description)

    def _build_index(self) -> None:
        vocab = self.vectorizer.get_feature_names_out()
        self._content = np.array([" " not in t for t in vocab], dtype=bool)
        self._pos = {iid: i for i, iid in enumerate(self.item_ids.tolist())}
        elig = np.flatnonzero(self.eligible)
        self._all_pool = (elig, self.X[elig])
        self._cluster_pool = {}
        if self.kmeans is not None:
            for k in range(self.config.n_clusters):
                idx = elig[self.labels[elig] == k]
                self._cluster_pool[k] = (idx, self.X[idx])
        # カテゴリ一致フォールバック用: 新着順（created_at 降順、同時刻は item_id 昇順）
        order = sorted(elig.tolist(), key=lambda i: (self.created_at[i], -i), reverse=True)
        self._newest = np.array(order, dtype=np.int64)

    def _to_cluster_space(self, X):
        if self.svd is None:
            return X
        return normalize(self.svd.transform(X))

    # ------------------------------------------------------------ inference
    def transform(self, name: str | None, description: str | None):
        return self.vectorizer.transform([self._text(name, description)]).tocsr()

    def predict_cluster(self, x) -> int | None:
        if self.kmeans is None or int(self._content[x.indices].sum()) == 0:
            return None
        return int(self.kmeans.predict(self._to_cluster_space(x))[0])

    def recommend(self, name: str | None, description: str | None, category: str | None = None,
                  exclude_id: str | None = None, k: int = 10) -> RecResult:
        """新規・既存商品の推薦。既存商品は exclude_id に自分の item_id を渡す."""
        return self.recommend_vector(self.transform(name, description), category, exclude_id, k)

    def recommend_vector(self, x, category: str | None, exclude_id: str | None,
                         k: int) -> RecResult:
        excl = self._pos.get(exclude_id) if exclude_id is not None else None
        if int(self._content[x.indices].sum()) < self.config.min_content_ngrams:
            return self.category_baseline(category, exclude_id, k)  # ゼロベクトル・未知語のみ

        cluster = None
        fallback = "none"
        if self.kmeans is None:
            pools = [self._all_pool]
        else:
            z = self._to_cluster_space(x)
            dist = self.kmeans.transform(z)[0]
            order = np.lexsort((np.arange(len(dist)), dist))
            cluster = int(order[0])
            pools = [self._cluster_pool[cluster]]
            n = _pool_size(pools, excl)
            if n < k:
                for c in order[1: 1 + self.config.max_neighbor_clusters]:
                    pools.append(self._cluster_pool[int(c)])
                    fallback = "neighbor_cluster"
                    n = _pool_size(pools, excl)
                    if n >= k:
                        break
                if n < k:
                    pools = [self._all_pool]
                    fallback = "global"

        idx = np.concatenate([p[0] for p in pools])
        scores = np.concatenate([np.asarray((p[1] @ x.T).todense()).ravel() for p in pools])
        if excl is not None:
            keep = idx != excl
            idx, scores = idx[keep], scores[keep]
        top = np.lexsort((idx, -scores))[:k]  # スコア降順、同点は item_id 昇順
        return RecResult(self.item_ids[idx[top]].tolist(), scores[top].astype(float).tolist(),
                         fallback, int(len(idx)), cluster)

    def category_baseline(self, category: str | None, exclude_id: str | None, k: int) -> RecResult:
        """EXP-C0-B／ゼロベクトル時のフォールバック.

        同一カテゴリの販売中商品を新着順に返し、不足分は他カテゴリの新着で補う。
        """
        excl = self._pos.get(exclude_id) if exclude_id is not None else None
        newest = self._newest[self._newest != excl] if excl is not None else self._newest
        same = newest[self.categories[newest] == (category or "")] if category else newest[:0]
        picked = same[:k]
        if len(picked) < k:
            rest = newest[~np.isin(newest, picked)]
            picked = np.concatenate([picked, rest[: k - len(picked)]])
        return RecResult(self.item_ids[picked].tolist(), [0.0] * len(picked), "category",
                         int(len(newest)))

    # ------------------------------------------------------- save / load
    def check_consistency(self) -> None:
        """vectorizer・SVD・KMeans・候補ベクトルの特徴空間の一致を検証（不一致は ValueError）."""
        v = len(self.vectorizer.vocabulary_)
        if self.X.shape[1] != v:
            raise ValueError("candidate vectors do not match vectorizer vocabulary")
        dim = v
        if self.svd is not None:
            if self.svd.components_.shape[1] != v:
                raise ValueError("svd does not match vectorizer vocabulary")
            dim = self.svd.components_.shape[0]
        if self.kmeans is not None and self.kmeans.cluster_centers_.shape[1] != dim:
            raise ValueError("kmeans does not match feature space")
        if len(self.item_ids) != self.X.shape[0] or len(self.labels) != self.X.shape[0]:
            raise ValueError("candidate metadata size mismatch")

    def manifest(self) -> dict:
        return {
            "model_version": self.model_version,
            "config": asdict(self.config),
            "n_items": int(self.X.shape[0]),
            "n_eligible": int(self.eligible.sum()),
            "n_features": int(self.X.shape[1]),
            "svd_components": self.config.svd_components,
            "n_clusters": self.config.n_clusters,
            "sklearn_version": sklearn.__version__,
        }

    def save(self, out_dir: Path) -> Path:
        """ml/models/ 配下（Git 管理外）に bundle.joblib と manifest.json を保存する."""
        self.check_consistency()
        out_dir = Path(out_dir) / self.model_version
        out_dir.mkdir(parents=True, exist_ok=True)
        state = {k: v for k, v in self.__dict__.items() if not k.startswith("_") and k != "Z"}
        joblib.dump(state, out_dir / "bundle.joblib", compress=3)
        (out_dir / "manifest.json").write_text(
            json.dumps(self.manifest(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return out_dir

    @classmethod
    def load(cls, model_dir: Path) -> Recommender:
        """自分で保存した bundle のみを読み込む（joblib で信頼できないファイルを読まない）."""
        model_dir = Path(model_dir)
        manifest = json.loads((model_dir / "manifest.json").read_text(encoding="utf-8"))
        state = joblib.load(model_dir / "bundle.joblib")
        if state.get("model_version") != manifest["model_version"]:
            raise ValueError("model_version mismatch between manifest and bundle")
        obj = cls(state["config"])
        obj.__dict__.update(state)
        obj.Z = obj._to_cluster_space(obj.X)
        obj.check_consistency()
        obj._build_index()
        return obj

    def component_sizes(self) -> dict[str, int]:
        """各構成要素を joblib（compress=3）で直列化したときのバイト数."""
        parts = {"vectorizer": self.vectorizer, "candidate_vectors": self.X,
                 "metadata": (self.item_ids, self.categories, self.created_at, self.eligible,
                              self.labels)}
        if self.svd is not None:
            parts["svd"] = self.svd
        if self.kmeans is not None:
            parts["kmeans"] = self.kmeans
        out = {}
        for name, obj in parts.items():
            buf = io.BytesIO()
            joblib.dump(obj, buf, compress=3)
            out[name] = buf.tell()
        out["total"] = sum(out.values())
        return out


def _pool_size(pools, excl) -> int:
    n = sum(len(p[0]) for p in pools)
    if excl is not None:
        n -= sum(int(np.any(p[0] == excl)) for p in pools)
    return n

