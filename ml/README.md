# 機械学習（AIコース必須要件）

> 🙇 現在準備中です。Demo Day（12/12）までに以下を実装し、`backend/` から推論 API として提供します。

| 種類 | タスク | 手法（予定） | データ |
| --- | --- | --- | --- |
| 教師あり学習 | 出品価格の予測（出品時に適正価格を提案） | LightGBM / scikit-learn 回帰 | MerRec（一部をサンプリング） |
| 教師なし学習 | 商品クラスタリング（似た商品のグルーピング・関連商品表示） | テキスト埋め込み + KMeans | MerRec（一部をサンプリング） |

## 予定ディレクトリ構成

```
ml/
├── notebooks/   # EDA・実験
├── src/         # 学習スクリプト（train_price.py / train_cluster.py）
├── data/        # 生データ（git 管理外）
└── models/      # 学習済みモデル（backend に同梱して推論）
```

データセット: https://huggingface.co/datasets/mercari-us/merrec
