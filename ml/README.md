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
├── models/      # 学習済みモデル（git 管理外。配布方法は未決定）
├── artifacts/   # 生成物（語彙・ベクトル・レポート等、git 管理外）
└── cache/       # キャッシュ・仮名化鍵（git 管理外）
```

データセット: https://huggingface.co/datasets/mercari-us/merrec

## 調査レポート（ML-00）

- [データセット調査・適合性評価](reports/ml00_dataset_research.md)（出典、利用条件、データ辞書、サンプル確認、比較、判定）
- [実験計画案](reports/ml00_experiment_plan.md)（ML-01 / ML-02 の実験、評価、リーク防止、デプロイ制約、確認事項）
- 調査用スクリプト: `ml/scripts/ml00_inspect_merrec.py`（標準ライブラリのみ。集計値のみを表示し、データは保存しない）
  - `python3 ml/scripts/ml00_inspect_merrec.py --metadata-only`（スキーマ・統計のみ）
  - `python3 ml/scripts/ml00_inspect_merrec.py --blocks 5 --seed 42`（行の取得を伴う。実施前に承認が必要）
  - 読み取る HTTP 本文は 1 リクエスト 5 MiB・合計 20 MiB まで、採用行数は最大 1,000 行
- 回帰テスト（外部通信なし）: `python3.12 -m unittest discover -s ml/tests -p 'test_ml00*.py' -v`（全テストは下記 ML-00-D1 の手順）

MerRec は CC BY-NC 4.0（Mercari, Inc.）で提供されています（公式実験コードは MIT）。データ本体・学習済みモデルはリポジトリに含めません。
`.gitignore` で `ml/data/`・`ml/models/`・`ml/artifacts/`・`ml/cache/` 全体を Git 管理外にしています（ML-00-D1 で適用）。

## データ取得基盤・共通前処理（ML-00-D1）

- [実装報告](reports/ml00d1_implementation_report.md)（取得処理、前処理・分割・近似重複・EDA の仕様、検証結果、制約）
- [実データ取得計画書・承認依頼](reports/ml00d1_acquisition_proposal.md)（利用条件、revision、12 シャード、容量・予算、出典表記案）
- コード: `ml/src/data_pipeline/`、CLI: `ml/scripts/prepare_merrec.py`、設定: `ml/configs/data_pipeline/`
- **実データ（商品行・Parquet 本文）は未取得。** 取得は承認ファイル `ml/configs/data_pipeline/merrec_approval.toml` の承認（現在は未承認）と `--execute` が必要。承認ゲートは誤操作防止のローカル制御であり、利用許諾ではない。
- 既定の実行では外部通信・実データ取得を行わない（前処理系は既定で合成データを対象にする）。
- ML-00-D1-R1（独立品質レビュー指摘への対応）：メタデータ取得経路の限定、ロック取得後の再確認と予約による累積予算管理、HTTP フレーミング・リダイレクトの検証、保存先のシンボリックリンク拒否、型付きタイブレーク、出力ファイルからの独立したリーク検証、EDA の分母の明確化、空データの安全な停止（[実装報告 §11](reports/ml00d1_implementation_report.md)）。
- 終了コード：0 正常、1 エラー、2 引数エラー、3 承認ゲート不合格、4 データ不足（`E_DATA_INSUFFICIENT`）。
- 取得が異常終了した場合（`D_LOCKED`・`D_RESERVATION_PENDING`）：取得処理が動いていないことを確認してから `download --recover`（通信なし。未精算の予約を全額消費として精算する。記録を削除して予算を初期化しない）。
- 仮名化鍵（`ml/cache/data_pipeline/pseudonym.key`、32 バイト・権限 0600）を紛失した場合は自動で再生成しない。`processed/<revision>/rec/` を明示的に削除してから `build-rec` を再実行する（仮名 ID が変わる）。

```bash
# ML 専用の仮想環境（backend/.venv とは別。依存は pyarrow のみ）
python3.12 -m venv ml/.venv
ml/.venv/bin/pip install -r ml/requirements-data.txt

# ML-00-D1 で実行したもの
ml/.venv/bin/python ml/scripts/prepare_merrec.py manifest --fetch-metadata --write  # Hub メタデータのみ
ml/.venv/bin/python ml/scripts/prepare_merrec.py plan             # 取得計画・承認状態（通信なし）
ml/.venv/bin/python ml/scripts/prepare_merrec.py check-approval   # 承認ゲート（通信なし）
ml/.venv/bin/python ml/scripts/prepare_merrec.py download         # dry-run（通信なし）
ml/.venv/bin/python ml/scripts/prepare_merrec.py demo-synthetic   # 合成データで validate〜leak-check

# ML-00-D2 で承認後に実行する予定のもの（未実行）
ml/.venv/bin/python ml/scripts/prepare_merrec.py download --execute
for step in validate build-price split build-rec eda leak-check; do
  ml/.venv/bin/python ml/scripts/prepare_merrec.py "$step" --source real || break
done
```

回帰テスト（外部通信なし、ML-00 の 73 件・D1 の 80 件・R1 の 85 件、計 238 件）は ML 用仮想環境で実行する（`pyarrow` が必要）:

```bash
PYTHONDONTWRITEBYTECODE=1 ml/.venv/bin/python -m unittest discover -s ml/tests -p 'test_*.py' -v
```

ML-00 の調査スクリプトのテストのみなら、従来どおり標準ライブラリだけで実行できる: `python3.12 -m unittest discover -s ml/tests -p 'test_ml00*.py'`。

## 日本語商品情報による類似商品推薦（ML-02-B、合成データ）

- [実験報告](reports/ml02b_experiment_report.md)（合成データ、正解ラベル、EXP-C0-B / C3 / C4 の比較、定性評価、採用方針）、集計値は `reports/ml02b_results.json`
- コード: `ml/src/recommendation/`、実行スクリプト: `ml/scripts/train_recommendation_ja.py`、設定: `ml/configs/recommendation/ml02b.toml`
- **すべて自作の合成データによる結果で、実環境での精度ではない。** MerRec は使っていない。

```bash
ml/.venv/bin/pip install -r ml/requirements-recommendation.txt
ml/.venv/bin/python ml/scripts/train_recommendation_ja.py
PYTHONDONTWRITEBYTECODE=1 ml/.venv/bin/python -m unittest discover -s ml/tests -p 'test_recommendation.py'
```
