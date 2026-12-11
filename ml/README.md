# 機械学習（AIコース必須要件）

> 🙇 現在準備中です。Demo Day（12/12）までに以下を実装し、`backend/` から推論 API として提供します。

| 種類 | タスク | 手法（予定） | データ |
| --- | --- | --- | --- |
| 教師あり学習 | 価格の参考値の予測（教師ラベルは MerRec の最早観測価格。取引成立価格・日本市場の適正価格ではない） | 中央値ベースライン / Ridge / LightGBM（構造化特徴量中心） | MerRec（条件付き候補・採用未決定） |
| 教師なし学習 | 商品クラスタリング（似た商品のグルーピング・関連商品表示） | 構造化特徴量 / 日本語 TF-IDF + KMeans（多言語埋め込みは必要時のみ） | MerRec（条件付き候補・採用未決定）とアプリ内商品。推薦対象はアプリ内の販売中商品 |

## 予定ディレクトリ構成

```
ml/
├── notebooks/   # EDA・実験
├── src/         # 学習スクリプト（train_price.py / train_cluster.py）
├── data/        # 生データ（git 管理外）
└── models/      # 学習済みモデル（配布方法は未決定。※現状 git 管理外なのは *.joblib のみ）
```

データセット: https://huggingface.co/datasets/mercari-us/merrec

## 調査レポート（ML-00）

- [データセット調査・適合性評価](reports/ml00_dataset_research.md)（出典、利用条件、データ辞書、サンプル確認、比較、判定）
- [実験計画案](reports/ml00_experiment_plan.md)（ML-01 / ML-02 の実験、評価、リーク防止、デプロイ制約、確認事項）
- 調査用スクリプト: `ml/scripts/ml00_inspect_merrec.py`（標準ライブラリのみ。集計値のみを表示し、データは保存しない）
  - `python3 ml/scripts/ml00_inspect_merrec.py --metadata-only`（スキーマ・統計のみ）
  - `python3 ml/scripts/ml00_inspect_merrec.py --blocks 5 --seed 42`（行の取得を伴う。実施前に承認が必要）
  - 読み取る HTTP 本文は 1 リクエスト 5 MiB・合計 20 MiB まで、採用行数は最大 1,000 行
- 回帰テスト（外部通信なし）: `python3.12 -m unittest discover -s ml/tests -p 'test_*.py' -v`

MerRec は CC BY-NC 4.0（Mercari, Inc.）で提供されています（公式実験コードは MIT）。データ本体・学習済みモデルはリポジトリに含めません。
現在の `.gitignore` が除外するのは `ml/data/` と `ml/models/*.joblib` のみです。生成物を作る前に除外範囲を広げる案を[調査報告 §8.5](reports/ml00_dataset_research.md) に記載しています。
