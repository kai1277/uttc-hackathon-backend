# ML-00-D1 MerRec データ取得基盤・共通前処理 実装報告

- 作成日: 2026-12-12
- 作業ブランチ: `feature/ml-data-pipeline`（分岐元: `origin/main` = `bfbded2`、ML-00 マージ後）
- 前提資料: [ml00_dataset_research.md](./ml00_dataset_research.md)、[ml00_experiment_plan.md](./ml00_experiment_plan.md)
- 取得計画・承認依頼: [ml00d1_acquisition_proposal.md](./ml00d1_acquisition_proposal.md)
- **ML-00-D1 では実データ（商品行・Parquet 本文）を取得していない。** 外部へのアクセスは Hub API のメタデータ（revision・ファイル一覧）とデータセットカード `README.md` の参照のみ。検証はすべて合成データとモックで行った。モデル学習は行っていない。
- 本書の数値のうち「合成データ」と記したものは、乱数で生成した架空データの集計であり、**MerRec の実測値ではない**。
- **ML-00-D1-R1（独立品質レビュー指摘への対応）の内容は §11 にまとめた。** §1〜§10 は R1 後の仕様に更新している。

---

## 1. 実装構成

| パス | 役割 |
| --- | --- |
| `ml/configs/data_pipeline/merrec.toml` | 設定（repo・revision（完全 SHA）・対象月・シャード数・シード・予算・保存先・分割境界・近似重複・サンプル数） |
| `ml/configs/data_pipeline/merrec_manifest.json` | 取得 manifest（Hub メタデータのみ。Git 管理対象） |
| `ml/configs/data_pipeline/merrec_approval.toml` | 承認記録（初期状態は取得不可） |
| `ml/src/data_pipeline/config.py` | 設定の読み込み・検証、保存先の制限（`ml/data`・`ml/artifacts`・`ml/cache` のみ、シンボリックリンク拒否） |
| `ml/src/data_pipeline/fsutil.py` | 【R1】保存先の検証（信頼できる基準からのリンク拒否）と原子的な書き込み（一意な一時ファイル・fsync） |
| `ml/src/data_pipeline/http_safety.py` | 【R1】HTTP フレーミング（Content-Length / Transfer-Encoding / Content-Encoding / パーサー状態）と URL の検証 |
| `ml/src/data_pipeline/leakcheck.py` | 【R1】出力ファイル・元シャードからの独立したリーク検証 |
| `ml/src/data_pipeline/manifest.py` | Hub メタデータ取得（上限・タイムアウト付き）、シャード選定、manifest、承認ゲート |
| `ml/src/data_pipeline/download.py` | ファイル単位のストリーミング取得と検証（既定 dry-run） |
| `ml/src/data_pipeline/schema.py` | 25 列のスキーマ、列の役割（学習特徴量／管理用／禁止列） |
| `ml/src/data_pipeline/quality.py` | シャード読み込み（UTC 化）、品質検証、リーク不変条件の検査 |
| `ml/src/data_pipeline/preprocess.py` | 価格予測用（1 行 1 商品）・推薦評価用（1 行 1 イベント）データの生成、仮名化、時点スナップショット |
| `ml/src/data_pipeline/split.py` | 時系列分割、近似重複の除外、安定ハッシュによるサンプリング |
| `ml/src/data_pipeline/eda.py` | EDA（集計値のみ） |
| `ml/src/data_pipeline/synthetic.py` | 合成データ生成（テスト・EDA 処理の検証専用） |
| `ml/scripts/prepare_merrec.py` | CLI |
| `ml/tests/data_pipeline/` | 回帰テスト 165 件（D1 の 80 件 + R1 の 85 件、外部通信遮断） |
| `ml/requirements-data.txt` | ML 専用の依存（`pyarrow==26.0.1` のみ） |

構成案からの調整と理由：
- **`synthetic.py` を追加**：CLI の `demo-synthetic`（合成データでの EDA・リーク検証の実行）とテストで同じ生成器を使うため。
- **パッケージの読み込み方法**：`ml/tests/data_pipeline/`（テストのパッケージ名 `data_pipeline`）と `ml/src/data_pipeline/` が同名になり、`unittest discover -s ml/tests` で衝突する。`ml/src/__init__.py` は担当範囲外のため作らず、パッケージ内は相対 import とし、利用側（CLI・テスト）は `ml/` を `sys.path` に加えて `src.data_pipeline`（暗黙の名前空間パッケージ `src`）として読み込む。後続の `ml/src/recommendation/` 等も同じ方式で衝突を避けられる。
- **依存は `pyarrow` のみ**：前処理を pyarrow の compute・group_by・join とシャード単位の読み込みで実装したため pandas・numpy は不要（pyarrow 26 は実行時に numpy を必要としない）。メタデータ取得・ファイル取得は標準ライブラリ `urllib` で行い、`huggingface_hub` は採用しない（§2.3）。
- **`ml/models/` 等は作成していない**：生成物ディレクトリは実行時に作られ、`.gitignore` で除外される。

## 2. データ取得処理

### 2.1 revision と manifest
- 設定の `revision` は 40 桁の完全なコミット SHA のみ受け付ける（`main`・短縮 SHA・大文字は `ConfigError`）。
- `manifest --fetch-metadata` は Hub API の `revision/<sha>`（応答の `sha` が設定値と完全一致することを確認）と `tree/<sha>/<月>` のみを取得する。1 リクエストの本文上限 2,000,000 bytes、manifest 生成全体の累積上限（§11 R1-01）、タイムアウト 60 秒、リダイレクト非追従（応答本文も読まない）、ページ数上限 5、再試行なし。ページネーション先は対象 repo・repo_type・revision・月の tree API パスに完全一致し、許可したクエリ（`cursor` 必須・`expand`・`limit`）のみを持つ URL に限定する（通信前に検証、循環は停止）。上流の本文・例外メッセージは出力せず分類コードのみ。
- 各エントリは `<月>/<12 桁>.parquet` のみ採用し、`size == lfs.size`、LFS oid（SHA-256）・git oid の形式を検証する。他の月・ファイル・ディレクトリは件数のみ記録する。
- manifest には repo・revision・取得日時（UTC）・ライセンス・月別の全シャード数とバイト数・選定ファイル（パス・サイズ・SHA-256・git oid）・合計サイズ・選定シードと方法・予算・利用条件の確認状態（`unconfirmed`）・取得状態を記録する。取得時の検証結果（受信バイト数、ローカル SHA-256、成否）は `ml/data/merrec/raw/<revision>/acquisition_record.json`（Git 管理外）に記録する。
- 承認の対象は「repo・revision・ファイル（パス・サイズ・SHA-256）・シード・予算」の正規化 JSON の SHA-256（manifest ダイジェスト）。

### 2.2 承認ゲート
取得（`download --execute`）は以下をすべて満たす場合のみ開始する。1 つでも欠ければ通信前に `D_GATE` で停止する。

1. `merrec_approval.toml` の `status = "approved"`
2. `license_review_status = "confirmed_by_project_management"`
3. 承認 revision ＝ 設定の revision ＝ manifest の revision
4. 承認 manifest ダイジェスト ＝ 現在の manifest のダイジェスト（対象ファイル・サイズ・ハッシュ・シード・予算のいずれかが変われば不一致）
5. 承認予算 ＝ 設定の予算、かつ manifest の合計サイズ ≤ 承認予算
6. 承認者・承認日時・承認記録の記入。承認日時は有効な UTC（`YYYY-MM-DDTHH:MM:SSZ`、実在する日時、2026 年以降・未来でない）【R1 P04】
7. 承認時のライセンス表記 `approved_license_tag` ＝ 設定の `license` ＝ manifest の `license_tag`【R1 P03】
8. CLI の `--execute`（既定は dry-run で通信しない）
9. 実取得ではロック取得後に 1〜7 と manifest を**再確認**する（ロック前の計画は実行しない）【R1-02】

環境変数は参照しない。実行引数（`--execute`）は 8 のみに対応し、利用条件の確認状態を変えない。**承認ゲートは誤操作を防ぐためのローカル制御であり、利用許諾そのものでも強固なセキュリティ境界でもない**（ファイルを書き換えれば通過できる。承認の実体は全体管理側がレビューした承認ファイルの変更）。初期状態は `not_approved`／`unconfirmed`。

### 2.3 取得経路の比較と選定

| 観点 | `huggingface_hub.hf_hub_download` | 標準ライブラリ `urllib` のストリーミング（採用） |
| --- | --- | --- |
| revision 固定 | 可能 | resolve URL に完全 SHA を埋め込む |
| 受信量の上限 | ライブラリ内部のキャッシュ・再開・再試行・Xet 経由の取得があり、アプリ側で上限を強制できない | アプリが読む本文を期待サイズまでに制限し、超過・不足を検出できる |
| 保存先 | 独自キャッシュ（`local_dir` 指定時もメタデータを作成） | 指定ディレクトリのみ |
| 実装量 | 小 | 小（HTTP クライアントは独自実装しない。リダイレクト許可リストのみ追加） |

### 2.4 取得処理の仕様
- 保存先：`ml/data/merrec/raw/<revision>/<月>/<シャード>.parquet`。manifest のパスは絶対パス・`..`・バックスラッシュ・シンボリックリンク経由の脱出を拒否（`D_PATH`）。設定の保存先も `ml/data` 配下に限定。
- 取得前：既存ファイルはサイズと SHA-256 を検証し、一致すれば再取得しない（`already_present`）。不一致なら上書きせず停止（`D_EXISTING_MISMATCH`）。予算は**同じ manifest に対する過去の実行の受信量を含む累積**で判定し、超えるなら開始しない（`D_BUDGET`）。同時実行はロックファイルで拒否（`D_LOCKED`）。
- 通信：`https://huggingface.co/datasets/mercari-us/merrec/resolve/<revision>/<path>`。リダイレクトは https かつ `huggingface.co`・`*.hf.co`・`*.huggingface.co` のみ、最大 3 回。`Accept-Encoding: identity`、タイムアウト 60 秒、自動再試行なし。HTTP エラーの本文は読まない。
- 受信：`Content-Length` が期待サイズと異なれば本文を読まずに停止（`D_LENGTH_HEADER`）。1 MiB 単位で期待サイズまで読み、`.part` に書き込みながら SHA-256 を計算。期待サイズ到達後に 1 バイト読めたら超過（`D_OVERSIZE`）、途中で終わったら不足（`D_TRUNCATED`）、タイムアウト・切断は `D_TIMEOUT`／`D_NETWORK`。
- 検証：SHA-256 が manifest の LFS oid と一致した場合のみ `fsync` して原子的に置き換える（`D_HASH`）。失敗時は `.part` を削除し、以降のファイルへ進まず停止。前回の `.part` は採用せず削除してから取得する（再開取得はしない）。
- 前処理系（`--source real`）は、manifest のサイズ・SHA-256 と一致するローカルファイルが 12 件揃っている場合のみ実行する（`D_MISSING`）。
- 制約：上限はアプリケーションが受信・保存する HTTP 本文バイト数に対するもので、HTTP ヘッダー、TLS、リダイレクト応答、OS・ライブラリの先読み・再送を含む物理的な通信量全体は保証しない。

## 3. 前処理仕様

### 3.1 データ品質検証（`validate`）
- 全 25 列の存在と型を検証（int64／float64／string（large_string 可）／timestamp）。不足・型不一致・読めないファイルは `SchemaError` で停止（列名のみ表示）。
- `stime` は UTC・マイクロ秒に統一（tz なし → UTC として解釈、tz あり → UTC へ変換）。
- 集計：null 数、空文字列（空白のみを含む）数、価格の null／NaN／±inf／0 以下、`stime` の null・期間前・期間後、`item_id` の null・0 以下、未知の `event_id`、`sequence_length` ≤ 0、`item_condition_id` の値別件数（0〜5・その他・null）、名称と ID の null の不一致、ブランドの不整合、重複イベント（`user_id, session_id, sequence_id, stime, item_id, event_id` が同一）、ID と名称の対応の多重度（c1→c0、c2→c1、状態・送料負担・ブランド）、想定外の列数。
- 列ごとの扱い（一律の除外・補完はしない）：

| 列 | 扱い |
| --- | --- |
| item_id | null の行は商品に帰属できないため両系統から除外（件数記録）。値の意味は解釈しない |
| stime | null の行を含む商品は最早時刻を決められないため価格系統から除外。期間外は分割段階で除外 |
| price | null・NaN・±inf・0 以下は無効。**最早観測行の価格が無効な商品は除外し、後続時刻の価格で置き換えない**。上限側の外れ値は前処理では除外しない（学習時に train から決める：ML-00 実験計画 §2.1） |
| name | null・空文字列は欠損として保持（正規化タイトルは空） |
| c0/c1/c2 | null は欠損カテゴリとして保持。名称と ID の不整合は件数のみ |
| brand | `brand_id=0` かつ `brand_name` null を欠損ブランドとして保持。その他の不整合は件数のみ |
| item_condition_id | 値をそのまま保持。**ID 0 の意味は未確認のため解釈しない** |
| shipper_id | 値をそのまま保持。**どちらが負担するかの対応は推測しない**（名称列を参照） |
| size / color | null・空文字列は欠損として保持 |
| user_id / session_id / sequence_id / event_id | 推薦評価系統でのみ必須。null・空・未知の event_id の行は推薦評価系統から除外（件数記録） |

### 3.2 価格予測用データ（`build-price`、ML-00 実験計画 §1.1）
全イベントを一括で読み込まず、シャード単位で必要列のみを読む 2 パス方式：

1. **パス 1**：各シャードから `item_id, stime` のみを読み、item_id ごとに最小 stime・行数・stime null 行数を集約 → 全シャードの部分集約をさらに集約し、**全取得シャードを通じた最早観測時刻**を確定する。
2. stime null の行を持つ商品を除外（`stime_null_rows_present`）。
3. **パス 2**：各シャードから価格予測用の列のみを読み、全体の最早時刻と一致する行（候補行）だけを抽出する（行番号 `source_row` とシャード名 `source_file` を保持）。
4. 候補行に無効な価格が 1 つでもあれば除外（`earliest_price_invalid`）。後続時刻の価格には置き換えない。
5. 候補行に異なる価格があれば除外（`earliest_price_conflict`）。
6. 同一価格で属性が異なる場合は ML-00 の決定規則：属性列（`name, c0_id, c1_id, c2_id, brand_id, item_condition_id, size_id, color, shipper_id`）を `None→""` としたキー順固定の JSON の辞書順最小の行を採用。第 1 キーが同値の場合に限り、全特徴量列の JSON、`(source_file, source_row)` の順で決める（行順・シャード順に依存しないための補助規則。ML-00 の規則は変更していない）。競合は `attr_conflict` として件数と商品ごとのフラグを記録（競合商品を除外した感度分析に使える）。
7. ラベル（`label_price`）・属性・時刻（`first_seen_utc`）は採用した 1 行から取得する。
8. 出力列：`item_id, label_price, first_seen_utc`、特徴量候補 16 列（カテゴリ階層の ID・名称、ブランド、状態、送料負担、サイズ、色、商品名）、管理用（`product_id, source_file, source_row, n_rows_total, n_candidate_rows, attr_conflict`）。`user_id`・行動ログは読み込まない。
9. 記録：読み込みイベント数、`item_id` null 行数、商品数、除外理由別件数、属性競合数、複数イベントを持つ商品数、出力件数（出力＋除外＝全商品を検査）。

教師ラベルの名称は「最早観測価格（取得した MerRec のサンプル内で、各 item_id について最も早く観測された商品価格、USD）」に統一し、初回出品価格・成約価格とは称さない。

特徴量と管理用列の区別：`schema.feature_columns()` は許可リスト（16 列）に含まれる列のみを返し、`assert_no_leaky_features()` は `user_id`・`session_id`・`sequence_id`・`sequence_length`・`event_id`・`stime`・`item_id`・`product_id`・価格・ラベル・分割・サンプル情報等を含む列集合を拒否する。

### 3.3 推薦評価用データ（`build-rec`、ML-02-A）
- 1 行 1 イベント（商品単位に集約しない）。列：`user_pseudo_id, sequence_id, session_id, sequence_length, stime, item_id, event_id`、イベント時点の商品属性（`name, price, c0_id, c1_id, c2_id, brand_id, item_condition_id, size_id, color, shipper_id`）、`source_file`、`period`（イベント時刻による train／valid／test／期間外。評価プロトコルの適用は後続タスク）。
- 系列は `(user_id, sequence_id)`、セッションは `(user_id, session_id)` の複合キーで扱う（ID は User-level unique）。
- 系列単位の抽出：`sequence_fraction < 1` の場合、`blake2b(f"{seed}:sequence:{user_id}:{sequence_id}")` が閾値未満の系列の全イベントを残す（既定 1.0 = 取得シャード内の全系列）。
- 完全重複イベント（キー列と属性がすべて同一）は 1 件に集約し件数を記録。
- 記録：系列数・セッション数、系列の部分欠落（観測イベント数 < `sequence_length`）の件数と率、観測数 > 長さ、系列内で長さが不一致、シャード別のイベント数。
- **ユーザー識別子の仮名化**：`HMAC-SHA256(秘密鍵, "user:<user_id>")` の先頭 20 桁（16 進）。秘密鍵は 32 バイトの乱数で `ml/cache/data_pipeline/pseudonym.key`（Git 管理外、権限 0600）に保存し、値を出力しない。同じ鍵なら再現可能、鍵を作り直すと別の仮名になる（系列構造は変わらない）。生の `user_id` と対応表は保存しない。MerRec の `user_id` は既に仮名化されているが、二重の仮名化により派生データと元データの直接の突合を防ぐ（鍵を持つ者は再計算できるため匿名化ではない）。
- **クエリ時点の属性**：各イベント行はその時点のスナップショットを保持する。`latest_snapshot_as_of(events, t)` は `stime <= t` の行のみから item ごとの最新属性を返し、`check_candidates_as_of(candidates, t)` は候補の属性時刻が t より後であれば停止する（後続の推薦実装で使用）。候補期間・正解イベント・24 時間評価窓は ML-00 実験計画 §3.1 のとおりで、本タスクでは実装していない。

## 4. 分割・近似重複仕様（`split`）

実行順序（固定）：
1. 価格予測用データ（全商品）を入力とする。
2. `first_seen_utc` で分割：**train ＝ 2023-05-01〜09-01 未満、valid ＝ 09-01〜10-01 未満、test ＝ 10-01〜11-01 未満（すべて UTC）**。範囲外・null は `out_of_period` として除外（件数記録）。同一 item_id は 1 行のため分割間で重複しない（検査も行う）。
3. 近似重複キー：基本キー `(正規化タイトル, c2_id（欠損時 c1_id）, brand_id)`。正規化は NFKC → 小文字化 → 記号除去 → 連続空白の圧縮。正規化タイトルが 2 トークン以下、**train 内**で同一正規化タイトルが 50 件以上（汎用タイトル）、ブランド欠損（brand_id 0／null）の場合は `item_condition_id` と `size_id` を加えた厳格キー。厳格かどうかは基本キーの構成要素だけで決まる。キーはハッシュ化して保存（タイトル文字列を保持しない）。product_id は使わない。
4. train に存在するキーを持つ valid・test の商品を除外（`near_dup_of_train`）→ 残存 valid に存在するキーを持つ test の商品を除外（`near_dup_of_valid`）。**他の分割へ移動しない**。判定は母集団全体（サンプリング前）で行う。train 内の重複は除外しない。
5. 記録：分割前後の商品数、除外数・率（分割別・理由別）、厳格キーでの除外数、グループサイズ分布、c0 分布（ID）と価格帯分布（固定 USD 区分）の除外前後。過剰除外の兆候は分割別・c0 別の除外率とグループサイズ分布で確認する。
6. 除外前・除外後の区別：除外商品も `near_dup_excluded`・`near_dup_reason` 付きで保持し、主評価は除外後、補助評価は除外前（同じサンプル閾値以下の全商品）で行える。

サンプリング：
- `sample_hash = blake2b(f"{seed}:item:{item_id}", digest_size=8) / 2**64`（シード 42。組み込み `hash()` は使わない。異なる `PYTHONHASHSEED` のプロセスで同じ値になることをテストで確認）。
- 近似重複除外後の商品をハッシュ値の昇順に並べ、N 件目の値を閾値とする（開発 1 万 ⊂ 本実験 5 万 ⊂ 比較 10 万の入れ子）。除外前の評価用サンプルは同じ閾値以下の全商品（除外商品を含む）。サンプルは分割をまたいで抽出し、各分割の比率は母集団に従う。
- 件数が不足する場合は `insufficient: true` と利用可能件数を記録し、追加取得は行わない。

test の運用方針：
- test は `processed/price/holdout/test.parquet` に分けて保存し、学習・デバッグのコードは train・valid のファイルのみを読む。
- EDA は test の件数のみを集計し、教師ラベルの統計は train・valid のみで算出する（分割レポートの価格帯分布の除外前後比較は例外として test も集計する）。
- 前処理器の fit・統計量・閾値（汎用タイトル判定を含む）は train のみから決める。test の評価は確定したモデル・設定で 1 回のみ（ML-00 実験計画 §1.3）。

## 5. リーク検証（`leak-check`）
不変条件に違反すると `InvariantError`（固定コード）で停止する。

| 検査 | コード |
| --- | --- |
| 同一 item_id が複数行・複数分割に存在しない | `I_ITEM_IN_MULTIPLE_ROWS` |
| 各分割の `first_seen_utc` が境界内（時系列順序） | `I_SPLIT_TIME_ORDER` |
| 近似重複キーが train→valid/test、valid→test の残存データに存在しない／train は除外されていない | `I_NEAR_DUP_ACROSS_SPLITS`／`I_TRAIN_EXCLUDED` |
| 教師ラベルが有効値 | `I_INVALID_LABEL` |
| 教師ラベル・属性・時刻・product_id が同じ観測行由来（`source_file` の `source_row` を再読込して照合。R1 で固定シードの層別サンプルに変更。§11 R1-09） | `I_LABEL_ATTR_PROVENANCE` |
| 学習特徴量に ID・行動ログ・時刻・ラベル等が含まれない | `I_LEAKY_FEATURES` |
| 推薦評価用データのイベント件数が抽出数 − 重複除去数と一致（履歴を失っていない）、生の user_id がない、キーに null がない | `I_EVENT_HISTORY_LOST`／`I_RAW_USER_ID`／`I_REC_NULL_KEY` |
| 推薦候補の属性時刻がクエリ時刻以前（後続実装用） | `I_FUTURE_SNAPSHOT` |

未来属性の排除は、(a) 属性を最早観測行から取得する構成、(b) 由来行の照合、(c) テスト（後続時刻の属性更新が反映されないこと）で担保する。

R1 で、`leak-check` は実装が生成した成功フラグではなく、物理ファイル・商品属性・元シャードから再計算して照合する独立検証に変更した（検査範囲・追加コード・限界は §11 R1-09）。

## 6. EDA 仕様（`eda`）
- 生イベント（シャード単位で集約）：総イベント数、ユニーク商品数・ユーザー数、複合セッション数・複合系列数、シャード別・月別（`stime`）件数、商品ごとのイベント数（分位点）、上位 1% の商品が占めるイベント比率、列別の欠損率、商品状態・c0・送料負担・行動種別の構成（既知の安全なラベルのみ。それ以外は `<other>`）、価格変化のある商品数、属性別の変化のある商品数。
- 価格予測用（近似重複除外後）：分割別の件数、train・valid の教師ラベルの平均・最小・最大・分位点（線形補間）・価格帯別件数・状態 ID 別件数（test は件数のみ）。
- 前処理・分割・推薦の記録：除外理由別件数、分割件数、近似重複の除外数、系列の部分欠落率。
- 出力は `reports/eda.json`（Git 管理外）。商品名・ユーザー ID・商品 ID・セッション ID・product_id 等の個別値は出力しない（テストで検証）。合成データの場合は「MerRec の実測値ではない」旨を `note` に記録する。

## 7. 合成データによる検証結果

### 7.1 回帰テスト（外部通信を遮断）
`socket.connect`・`connect_ex`・`create_connection` をモックで遮断した状態で実行。HTTP はフェイクのオープナーで代替。

| ファイル | 件数 | 主な内容 |
| --- | ---: | --- |
| `test_acquisition.py` | 40 | revision 未指定・短縮・`main`、保存先の脱出、シャード選定の再現性・入力順非依存、他月・非シャードの混入防止、不足時停止、manifest 不一致・revision 不一致・パストラバーサル、メタデータの上限・タイムアウト・revision 不一致・ページ URL、承認ゲート（未承認・各不一致・予算超過・環境変数で承認されない）、dry-run で通信しない、未承認時の取得拒否、成功・再実行時の重複取得防止、Content-Length 不一致、途中切断、本文不足・超過、ハッシュ不一致、HTTP エラー、前回の `.part` の不採用、破損した既存ファイル、累積予算、同時実行、シンボリックリンク、リダイレクト許可リスト |
| `test_preprocess.py` | 17 | 必須列不足、型不一致、読めないファイル、NaN・inf・欠損価格・0 以下、不正日時（null・期間外）、空文字列、重複イベント・対応の多重度、空データ、tz 付き時刻の UTC 化、複数イベントからの最早観測価格、シャードをまたぐ同一商品、無効な最早価格を後続価格で置き換えない、同一最小時刻の価格競合、属性競合の決定規則（行順・シャード順に非依存）、未来属性の排除、stime/item_id の null、由来行の照合と改ざん検出、特徴量に ID・行動ログが含まれない |
| `test_split_rec.py` | 15 | 月境界（マイクロ秒単位）・期間外、最早観測時刻による分割、近似重複（train→valid/test、valid→test、移動しない）、厳格キー、汎用タイトル閾値を train のみで決める、不変条件違反の検出、ハッシュのプロセス間安定性、入れ子サンプルの再現性・シード依存、不足時の報告、除外前後のビュー、イベント履歴の維持、セッション・系列の複合キー（異なるユーザー間の ID 共有）、系列の部分欠落、シャードをまたぐ系列と重複除去、無効行と仮名化、系列単位の抽出、時点スナップショット |
| `test_r1_acquisition.py`（R1） | 48 | §11 の取得経路・予算・HTTP・リダイレクト・保存先・設定・承認日時・ライセンス表記 |
| `test_r1_data.py`（R1） | 37 | §11 のタイブレーク・EDA・空データ E2E・破損データ検出・安全なエラー・鍵管理・再現性 |
| `test_eda_cli.py` | 8 | EDA の集計の正確性（手計算と照合）、空データ、個別情報（商品名・ID・セッション等）の非出力、test のラベル統計の非出力、CLI の既定動作（`plan` は通信しない、`download` は dry-run、`--execute` は承認ゲートで拒否、`manifest` はフラグ必須、`--source real` は検証済みファイルが必要）、合成データでの一括実行 |

### 7.2 合成データでの一括実行（`demo-synthetic`、乱数シード 20231001、3,000 商品から生成）
**以下は架空の合成データの集計であり、MerRec の実測値ではない。** 目的は処理が端から端まで動作し、不変条件と個別情報の非出力が満たされることの確認である。

| 項目 | 値（合成データ） |
| --- | ---: |
| 総イベント数 | 2,411 |
| ユニーク商品数 ／ ユーザー数 | 1,652 ／ 150 |
| 複合セッション数 ／ 複合系列数 | 388 ／ 388 |
| 価格予測用の商品数（除外 0） | 1,652 |
| 分割（除外前 → 除外後） | train 1,218 → 1,218 ／ valid 291 → 291 ／ test 143 → 140 |
| 近似重複による除外 | test 3（2.1%、すべて train との重複） |
| サンプル（開発 1 万件） | 不足（利用可能 1,649 件）として報告 |
| 系列の部分欠落率 | 51.0%（合成データは系列の一部を意図的に欠落させ、月をまたがせている） |
| リーク検証（R1 後） | passed（由来行・最早観測の照合 各 600 件（層別サンプル）、推薦イベント 2,411 件・系列 388 件を元シャードと照合） |
| レポート内の個別値 | 合成 ID・セッション・product_id の文字列が `quality.json`・`eda.json`・`leak_check.json` に 0 件 |

## 8. 既知の制約
- 実データでの動作・処理時間・メモリは未計測（ML-00-D2 で計測）。推薦評価用データの重複除去は全イベントを一度に保持するため、ピーク 3〜4 GB 程度を見込む【推定】（§11 P06）。
- 取得の上限はアプリケーションに渡された HTTP 本文バイト数に対するもので、ネットワーク全体の物理通信量は保証しない。
- 排他制御はローカルファイルシステム上の O_EXCL ロックファイルによる。ネットワークファイルシステム・Windows では検証していない。同一ユーザーによる意図的な記録・コードの改変や、検査と使用の間のファイル差し替えまでは防げない（§11）。
- 取得経路（resolve URL → CDN／Xet ブリッジへのリダイレクト）はモックでのみ検証した。実際のリダイレクト先が許可リスト外の場合は `D_REDIRECT` で停止する。
- 汎用タイトル判定（train 内で 50 件以上）は母集団全体の train で数えるため、取得規模によって判定結果が変わる。近似重複判定はサンプリング前の母集団で行うため、サンプルだけで見ると過剰除外になる可能性がある（除外率で確認する）。
- 由来行・最早観測の照合は (split, source_file) の層ごとの固定シードのサンプル（既定 50 件／層）。サンプル外の商品の誤りは全件の不変条件で検出できない場合がある（§11 R1-09）。
- 価格予測用データの属性競合の解決は、競合候補を持つ商品のみ Python で処理する（実データで件数が多い場合は時間がかかる）。
- 商品状態 ID 0・送料負担 ID の意味は未確認のまま値を保持している。
- `stime` は MerRec の論文の記載に従い UTC として扱う（Parquet 上は `isAdjustedToUTC=false`）。
- 合成データは MerRec の分布を再現していない。

## 9. 実行手順

```bash
# ML 専用の仮想環境（リポジトリのルートで。backend/.venv とは別）
python3.12 -m venv ml/.venv
ml/.venv/bin/pip install -r ml/requirements-data.txt
ml/.venv/bin/pip install ruff==0.8.4   # Lint 用（backend/requirements-dev.txt と同じ版）

# ML-00-D1 で実行したもの
ml/.venv/bin/python ml/scripts/prepare_merrec.py manifest --fetch-metadata --write  # メタデータのみ
ml/.venv/bin/python ml/scripts/prepare_merrec.py plan            # 通信なし
ml/.venv/bin/python ml/scripts/prepare_merrec.py check-approval  # 通信なし（未承認のため終了コード 3）
ml/.venv/bin/python ml/scripts/prepare_merrec.py download        # dry-run（通信なし、終了コード 3）
ml/.venv/bin/python ml/scripts/prepare_merrec.py demo-synthetic  # 合成データで validate〜leak-check
PYTHONDONTWRITEBYTECODE=1 ml/.venv/bin/python -m unittest discover -s ml/tests -p 'test_*.py' -v

# ML-00-D2 で承認後に実行する予定のもの（ML-00-D1 では実行していない）
ml/.venv/bin/python ml/scripts/prepare_merrec.py check-approval
ml/.venv/bin/python ml/scripts/prepare_merrec.py download --execute
for step in validate build-price split build-rec eda leak-check; do
  ml/.venv/bin/python ml/scripts/prepare_merrec.py "$step" --source real || break
done
```

終了コード：0 正常、1 エラー（分類コードを標準エラーに表示）、2 引数エラー、3 承認ゲート不合格、4 データ不足（`E_DATA_INSUFFICIENT`。学習・評価に使える生成物を作らずに停止）。

異常終了後の復旧（R1-06）：`download --recover`（通信なし）。手順は §11 R1-06。

## 10. 既存の商品属性・API／DB 契約との対応（読み取り専用で確認）

R1（P08）で、ローカル `main` の契約文書を `git show main:<path>` で読み取り専用で確認した（他の Worktree・main のファイルは変更していない）。

- 確認したコミット：`main` = `c26102616be863c582638155ef8286fb1504a9f1`（`c261026`。D1 の HEAD は `bfbded2`）
- 確認した文書：`docs/api-contract.md`、`docs/database-schema.md`、`docs/openapi.yaml`、`docs/architecture.md`

| 属性 | MerRec（D1 の出力列） | アプリの契約（main `c261026`） | 差分・ML 側の対応方針 |
| --- | --- | --- | --- |
| 商品名 | `name`（英語と推定、null・空あり） | `items.name` VARCHAR(100) 必須・空白のみ不可。M2 入力 `name`（必須） | 言語が異なる（日本語）。ML-01 で商品名を使う場合は言語差を評価に明記 |
| 商品説明文 | **なし** | `items.description` VARCHAR(2000) 必須。M2 入力 `description`（任意） | MerRec では学習できない。価格予測は説明文なしで学習し、説明文は使わないか別途扱う |
| ブランド | `brand_id` / `brand_name`（0／null を欠損） | `items.brand` VARCHAR(100) NULL 可（空文字は NULL に正規化）。M2 入力 `brand`（任意） | アプリは自由記述。MerRec のブランド名への表記ゆれ対応（正規化・未知ブランド）が必要 |
| 商品状態 | `item_condition_id`（1〜5 と意味未確認の 0）／名称 New・Like new・Good・Fair・Poor | `ItemCondition`: new / like_new / good / fair / poor / very_poor（6 区分）。M2 入力 `condition`（必須） | 区分数が異なる（アプリの `very_poor` に対応する MerRec の区分は未確認、ID 0 の意味も未確認）。対応表は ML-01 で定義 |
| 価格 | `label_price`（USD、最早観測価格、有限・正） | `items.price` INTEGER 1〜9,999,999（日本円）。M2 出力 `predicted_price` 整数円 1〜9,999,999 | 通貨・市場が異なる。円換算・範囲への丸めの方針と「参考値」の表示が必要（ML-00 の方針） |
| カテゴリ | `c0/c1/c2` の ID・名称（3 階層） | `categories`（階層なし、初期 11 件・固定 UUID）。「MerRec のカテゴリとの対応付けは ML 側のマッピングで調整」と明記。M2 入力 `category_id`（必須） | ML 側でアプリのカテゴリ → MerRec の c0（必要なら c1）への対応表を作成・保存する |
| 販売状態 | なし（推薦イベントの event_id のみ） | `ItemStatus`: listed / reserved / sold / withdrawn。M3 は `listed` のみ・自身を除く | 推薦候補の絞り込みはアプリ側の状態で行う。MerRec に対応する列はない |
| 送料負担 | `shipper_id` / `shipper_name` | **契約に含まれない** | 特徴量に使う場合はアプリで取得できない。ML-01 では使わないか、既定値で扱う |
| サイズ | `size_id` / `size_name` | **契約に含まれない** | 同上 |
| 色 | `color` | **契約に含まれない** | 同上 |

**API 契約・DB スキーマは変更していない。** 契約上 M2 の入力（`name`・`description`・`category_id`・`brand`・`condition`）は【暫定】であり、送料負担・サイズ・色を特徴量に含めるかどうかは ML-01 の判断事項として全体管理側に報告する。

## 11. ML-00-D1-R1：独立品質レビュー指摘への対応

### 11.1 必須修正

#### R1-01 メタデータページ遷移の制限（`manifest.py`）
- 取得先は Hub の公式メタデータ API の 2 種類のみ：`/api/<repo_type>s/<repo_id>/revision/<revision>`（クエリなし）と `/api/<repo_type>s/<repo_id>/tree/<revision>/<month>`。
- `validate_page_url()` が**通信前に**検証：https・ホスト `huggingface.co`・既定ポートのみ、URL 内認証情報・フラグメント・制御文字・非 ASCII・バックスラッシュ・不正ポートを拒否。パスは期待値と**文字列として完全一致**（パーセントエンコード・末尾スラッシュ・`..` の違いも不一致）。最初のページはクエリなし、次ページは `cursor`（必須、`[A-Za-z0-9._~+/=-]{1,1024}`）・`expand`（true/false）・`limit`（数字 4 桁以内）のみ、重複キー不可（`parse_qsl(strict_parsing=True)`）。
- Link ヘッダーは複数ヘッダー・複数 rel に対応し、`rel="next"` が複数ある・形式不正は拒否。相対 URL は現在のページ URL を基準に解決してから検証する。
- リダイレクトは `_RejectRedirect` で追従せず、**応答本文を読まずに閉じる**（標準ハンドラーは追従時に本文を `read()` する）。
- ページ数上限 5／月、同一 URL の再訪で停止（循環）、manifest 生成全体の累積本文上限（`min(20,000,000, metadata_max_bytes × 61)` bytes）と累積リクエスト数上限（`1 + 5 × 月数`）。
- 検証：Parquet の resolve URL、他の repo・revision・月・repo_type、Dataset Viewer の行取得 API、パーセントエンコード・相対 `..`、重複・未許可クエリ、認証情報・ポート・http を合成 Link ヘッダーで与え、いずれも 2 回目の通信を行わずに `E_PAGINATION` となることを確認。実 `OpenerDirector` に通信しない https ハンドラーを組み込み、302（`Content-Length: 9000000`）で本文を読まずに `E_REDIRECT` となることを確認。

#### R1-02 累積予算とロック（`download.py`）
- 実取得は「ゲート確認（ロック前） → **ロック取得** → manifest・承認の再読込（CLI はファイルから再読込し、ダイジェストが変われば `D_STALE_PLAN`） → ゲート・取得記録・既存ファイル・途中ファイル・累積・未取得・残予算の再計算 → ファイルごとに予約を永続化 → 取得 → 精算・永続化」の順。ロック前の計画は表示用で、実行には使わない。
- 予約から精算までロックを保持する。ロックは O_EXCL で作成するロックファイル（所有者の pid・ホスト・トークンを記録、自分のトークンのロックだけを削除）。同じ取得記録・保存先を使う別の実行経路（`download --execute`／`--recover`）は同じロックを使う。
- dry-run は通信せず、ロック後の再確認を省略する根拠にしない。
- 検証：Codex の競合（予算 = 合計サイズで 2 処理が同じ未取得計画を持つ）を、B のロック取得直前で停止 → A が全件取得 → B を再開、という割り込み順で再現。修正後、B は通信 0 回で全件 `already_present`、累積は合計サイズ（二重使用なし）。転送中の別実行は `D_LOCKED`、そのとき A の予約が記録に永続化されていることも確認。

#### R1-03 HTTP 受信量（`download.py`）
- すべての `read` に正の上限を明示し、上限は `min(chunk_bytes, 期待サイズの残り, 予約の残り)`。上限 0 以下の read は要求しない。
- 予約 = 期待サイズ。chunked（長さ不明）は終端確認に 1 バイトの追加 read が必要なため、予約を「期待サイズ + 1」とし、残予算で確保できない場合は**本文を読まずに** `D_BUDGET`。Content-Length で終端が決まる応答は追加 read をしない（余分な本文が送られても読まない）。
- `IncompleteRead.partial` は、その read 呼び出しでアプリに渡された部分本文だけを加算する（前回までの read は計上済み）。`http.client` は切断されたチャンクの途中バイトを partial に含めない（アプリに渡されない）ため計上しない。
- 想定外の例外（受信量を確定できない）では予約分を全額消費として記録する（`D_INTERNAL`）。
- 本文の完全性（期待サイズちょうど・chunked の終端・Content-Length のパーサー残量 0）と SHA-256 を確認できた場合のみ採用。異常応答後は後続ファイルを開始しない。
- 保証対象は**アプリケーションに渡された HTTP 本文バイト数**であり、ネットワーク全体の物理通信量ではない。

#### R1-04 リダイレクト（`download.py`）
- `_AllowlistRedirect` が 301/302/303/307/308 の応答本文を**読まずに閉じ**、Location を内部例外で返す（自動追従を無効化）。`_follow()` が最大 3 回まで明示的に追従し、各遷移先を https・許可ホスト（`huggingface.co`・`*.hf.co`・`*.huggingface.co`）・既定ポート・認証情報なしで検証、同一 URL・複数 URL 間のループを停止する。
- リクエストは `Accept-Encoding: identity` のみで認証ヘッダーを付けない（別ホストへ転送する認証情報がない）。署名付き URL・Location・上流本文は記録・出力しない。
- リダイレクト後も期待サイズ・SHA-256・予約の制約を同じく適用する。
- 検証：3 回まで成功・4 回目で `D_REDIRECT`、自己ループ・2 URL 間ループ・http・外部ホスト・類似ホスト・ポート・認証情報・Location なしを拒否。いずれも 3xx 応答の `read` が 0 回。署名付き URL の合成秘密文字列が取得記録・結果に含まれない。

#### R1-05 HTTP フレーミング・読み取り設定（`http_safety.py`、`config.py`）
- ML-00 の R1〜R3 と同じ規則をファイル取得・メタデータ取得の双方に適用：矛盾する複数の Content-Length・`"2, 9"`・符号・空要素を拒否（`"2, 2"` は受理）、Content-Length と Transfer-Encoding の併存を拒否、Transfer-Encoding は単一ヘッダーで `value.lower() == "chunked"`（`http.client` と同じ判定。末尾の空白・タブは拒否）のみ、Content-Encoding は identity のみ、どちらもない（切断で終端する）応答は拒否。独自判定と `HTTPResponse.chunked`・`length` の一致を読む前に確認。
- `chunk_bytes`（≤ 16 MiB）・`metadata_max_bytes`（≤ 50,000,000）は正の整数のみ（bool・0・負数・小数・文字列を拒否）。設定値を実際の read の上限に使う（テストで確認）。
- 検証：標準 `http.client.HTTPResponse` に生のバイト列を与えて上記を確認。不完全な chunked は `D_TRUNCATED`／`E_LENGTH`。

#### R1-06 取得記録・異常終了（`download.py`）
- 取得記録（`acquisition_record.json`、record_version 2）：repo・repo_type・revision・manifest ダイジェスト・予算・累積・直近の受信量・予約・実行履歴（run_id、消費量、累積、結果）・ファイル別状態。`validate_record()` が必須項目・型（bool を整数として受理しない）・値域・内部整合性（累積 = 実行履歴の合計、履歴の累積が単調、直近の受信量 = 最後の実行の消費量、予約は実行中の最後の実行に対応、ファイル一覧 = manifest、検証済みファイルの SHA-256 = manifest、検証済みサイズの合計 ≤ 累積）と、設定・manifest との対応を検証する。書き込み前にディスク上の累積より減少していないことも確認する。
- 書き込みは一意な一時ファイル → fsync → `os.replace` → ディレクトリ fsync。
- 予約を永続化してから通信し、精算後に予約を解除する。予約の永続化に失敗した場合は通信しない（`D_RECORD_WRITE`）。精算の書き込みに失敗した場合は予約がディスクに残る。
- 記録がないのに既存ファイル・途中ファイルがある場合は停止（`D_RECORD_MISSING`。途中ファイルも削除しない）。記録にない既存ファイルは `D_RECORD_MISMATCH`。`verified_local_files()` は記録の検証・予約なし・各ファイルの記録上の検証済み状態・実ファイルの SHA-256 をすべて要求する。
- **復旧手順（文書化）**：
  1. `download --execute` が `D_LOCKED` で止まった場合、まず取得処理が動いていないことを確認する。
  2. `download --recover`（通信なし）を実行する。ロックの所有者が同じホストの**存在しないプロセス**であれば、ロックを退避して取り直し、未精算の予約を**全額消費**として精算し（追加予算は発生しない）、途中ファイルを削除、置換済みのファイルは SHA-256 を検証して採用する。所有者が生存中・別ホスト・所有者情報が読めない場合は `D_LOCKED` で停止する（手動確認が必要。その場合も**ロックだけを削除しても予約は記録に残る**ため、次回の取得は `D_RESERVATION_PENDING` で止まり、`--recover` で消費扱いになる）。
  3. 記録を削除して予算を初期化する手順は設けない。予算が不足した場合は manifest の予算と承認ファイルの再承認が必要（ダイジェストが変わる）。
- 限界：利用者が記録・ファイル・コードを意図的にすべて削除・改変する行為までは防がない。

#### R1-07 保存先（`fsutil.py`、`config.py`、`download.py`、CLI）
- 信頼できる基準（実データは解決済みの `ml/`、合成データは `--synthetic-dir` の解決済みパス）から保存先までの**すべての既存要素がシンボリックリンクでない**ことを確認する（許可範囲内を指すリンクも一律に拒否）。パスは `resolve()` でリンクを辿らず字句的に組み立て、`..`・絶対パス・バックスラッシュを拒否する。
- 対象：正式ファイル・`.part`（O_EXCL・O_NOFOLLOW で作成）・一時ファイル・ロック・取得記録・仮名化鍵・前処理生成物・既存ファイルの再利用時（通常ファイルのみ）。
- 検証：`raw/<revision>` 自体のリンク（Codex 再現）、`data/` のリンク（設定読み込みで拒否）、取得記録・ロック・`.part`・既存シャード・許可範囲内の月ディレクトリのリンクを一時領域で作成し、いずれも拒否されリンク先に何も書かれないことを確認。
- 同じユーザー権限での悪意あるファイルシステム操作（検査と使用の間の差し替え等）に対する完全な隔離は保証しない。

#### R1-08 属性タイブレーク（`preprocess.py`）
- 第 1 キー（ML-00 承認済み：属性 JSON、None→""）は維持。第 1 キーが同値の場合、**型付き JSON**（`["null"]`・`["str", v]`・`["int", v]`・`["float", hex]` 等。null と空文字・数値と文字列を区別）を全特徴量列と `product_id` について比較する。最後に `(source_file, source_row)`。
- 第 2 キーまで同値の行は特徴量・管理属性・ラベル・時刻が完全に同一の「意味的に同一の行」で、物理的な由来位置（`source_file`・`source_row`）のみが異なる。この場合、採用される値は入力順に依存せず、由来列だけが辞書順最小の位置を指す。
- `attr_conflict` も型付きキーで判定する（color=None と color="" は競合として記録）。推薦用のスナップショット（`latest_snapshot_as_of`）も同じ二段のキー。
- 検証：同一シャード内の行順の反転、シャード間の配置・シャード順の反転の 6 通りで、価格予測用データ（由来列を除く全列）と推薦スナップショットがそれぞれ同一。

#### R1-09 データリーク検証の独立性（`leakcheck.py`、`schema.py`、`quality.py`、CLI）
- **9-1 物理ファイル**：train・valid・holdout/test を個別に読み込み、ファイルと `split` 列の一致（`I_SPLIT_FILE_MISMATCH`）、UTC 時刻が分割期間内（`I_SPLIT_TIME_ORDER`）、ファイル内・分割横断の item_id 重複（`I_ITEM_IN_MULTIPLE_ROWS`／`I_ITEM_ACROSS_SPLITS`）、欠損・読込不能（`I_FILE_MISSING`／`I_FILE_UNREADABLE`）を検査。サンプル規模別のファイルは作らず、閾値（`split_record.json`）と `sample_hash` で定義するため、閾値・規模別・分割別件数を実ファイルから再計算して照合し、入れ子関係も確認する（`I_SAMPLE_RECORD`／`I_SAMPLE_NESTING`）。
- **9-2 出力スキーマ**：`schema.PRICE_ITEMS_SCHEMA`（中間）・`PRICE_SPLIT_SCHEMA`（分割済み）を列名・順序・型で明示し、役割を `PRICE_COLUMN_ROLES`（feature 16 列・label 1 列・admin 14 列）で区別。**実際の出力列全体**を検査し（`I_FORBIDDEN_COLUMNS`／`I_OUTPUT_SCHEMA`）、許可列に絞ってから検査する循環処理を廃止。学習用の抽出インターフェース `schema.extract_features(table)` もテーブル全体を検査してから特徴量を返す。
- **9-3 近似重複**：保存済みのキー・フラグを使わず、商品属性からキー・厳格判定・除外理由を再計算（汎用タイトル閾値はサンプリング前の train 母集団のみ）し、全件照合（`I_NEAR_DUP_KEY_MISMATCH`／`I_NEAR_DUP_FLAG_MISMATCH`）。除外前後の件数を分割記録と照合。
- **9-4 最早観測価格**：(split, source_file) の層ごとに item_id のハッシュ順上位 50 件（固定シード 42）を抽出し、由来行の照合（ラベル・属性・時刻・product_id）に加え、**全取得シャードを横断して**その商品の最早観測時刻・最早時刻の価格の一意性と有効性・stime null の有無を再計算（`I_NOT_EARLIEST`／`I_EARLIEST_PRICE`）。除外商品の理由もハッシュ順上位 200 件を再計算（`I_EXCLUSION_REASON`）。
- **9-5 推薦イベント**：スキーマ・生の user_id（`I_RAW_USER_ID`）・キーの欠損と空白・event_id・仮名 ID の形式・完全重複（`I_REC_DUPLICATE`）・並び順（`I_REC_ORDER`）・period の再計算・件数の整合（読込 − 無効 = 有効、有効 − 系列抽出 = 抽出、抽出 − 重複除去 = 出力）を全件で検査。元シャードの読込件数・有効件数を独立に再集計し、ハッシュ閾値で選んだ系列（既定最大 500 系列）のイベント集合を元シャードから再構成して照合（`I_EVENT_HISTORY_LOST`）。
- **全件とサンプルの区別**：全件 = スキーマ・禁止列・ファイル整合・時刻・一意性・ラベル・近似重複・分割記録とサンプリング・推薦イベントの重複/順序/件数。サンプル = 由来行・最早観測・除外理由・推薦系列の元データ照合。サンプル外の商品の由来・最早観測の誤りは検出できない場合がある。
- **9-6 検証**：正常な合成 E2E 出力（3,000 商品）を複製して破損させ、Train/Test の交換、split 列の書き換え（交換後の書き換えを含む）、禁止列・未知列の追加、近似重複キー・除外フラグ・sample_hash の改変、後の観測行（実在行）への差し替え、ラベルの改変、推薦イベントの複製・大量複製・順序破損・欠落（件数を整合させた欠落を含む）・生 user_id の追加、必須ファイルの欠落・破損がすべて終了コード 1 と固定コードで失敗し、トレースバックを出さないことを確認。Codex の 3 件の再現（交換・user_id 追加・同一イベント複製）はそれぞれ `I_SPLIT_FILE_MISMATCH`・`I_FORBIDDEN_COLUMNS`・`I_REC_DUPLICATE` で失敗する。

#### R1-10 EDA（`eda.py`、`quality.py`）
- 生イベント総数（`events`）と有効識別子を持つイベント数（`events_with_item_id`・`events_with_user_id`）、欠損識別子行数を区別。ユニーク商品・ユーザーは非 null のみ。複合セッション・系列は「user_id 非 null かつ session_id／sequence_id が非 null・非空白」を有効キーとし、無効行数を別に記録。
- 価格：有効価格（有限かつ 0 より大きい）のみで統計・価格変化を算出。null・NaN・+inf・−inf・有限の 0 以下を区別して計数し、有効価格と無効価格の両方を持つ商品数は別指標。`numeric_summary` は非有限値を除外。比率の分母が 0 の場合は null、空データは `{"events": 0}`。JSON は `allow_nan=False` で書き込む。
- 重複の定義（P10）：`quality.duplicate_events_within_shard` = 同一シャード内で EVENT_KEY（user_id, session_id, sequence_id, stime, item_id, event_id）が一致する行の 2 件目以降の数。`recommendation.duplicate_events_removed_across_shards_exact` = 推薦用の有効・抽出済みイベントについて、全シャード横断で出力の全列（source_file を除く）が一致するものを 1 件に集約した数。対象・キーが異なる別指標。
- 検証：Codex の 3 行（欠損 ID 行・有効価格 10・Infinity）でユニーク商品数 1・ユーザー数 1・価格変化商品数 0。

#### R1-11 空データ・全件除外
- 価格予測用データ・推薦イベントは 0 件でも通常時と同じスキーマで出力する（`PRICE_ITEMS_SCHEMA.empty_table()` 等）。
- `split` は、商品 0 件またはいずれかの分割が近似重複除外後に 0 件の場合、分割ファイルを作らず（前回の分割ファイルも削除）、`split_record.json` に `data_status: insufficient` と理由を記録して `E_DATA_INSUFFICIENT`（終了コード 4）で停止する。`build-rec` も 0 件なら同様。以降の `leak-check` は入力欠落で失敗し、学習可能なデータとして扱わない。
- 検証（E2E）：空 Parquet、全件価格無効、全件時刻 null、全件期間外、test 0 件の 5 ケースで validate・build-price は成功（空でも同じスキーマ）、split は終了コード 4、トレースバックなし。

#### R1-12 安全なエラー処理
- HTTP：`BadStatusLine`・`LineTooLong` 等の `http.client.HTTPException` → `E_PROTOCOL`／`D_PROTOCOL`、`RemoteDisconnected` 等の接続エラー → `E_NETWORK`／`D_NETWORK`、`IncompleteRead` → `E_LENGTH`／`D_TRUNCATED`、チャンクサイズ行の `ValueError` → `*_PROTOCOL`。
- ローカル：通信エラー（`D_NETWORK`）とローカル書き込み（`D_IO`）・読み込み（`D_IO_READ`）・取得記録（`D_RECORD*`）を区別（P09）。Parquet の読込・スキーマ → `S_UNREADABLE`／`S_*`、鍵 → `K_*`、設定 → `ConfigError`（`E_CONFIG`）、前段出力の欠落・破損 → `E_INPUT_MISSING`／`E_INPUT_CORRUPT`、その他の OSError → `E_LOCAL_IO`、Arrow 例外 → `E_DATA_UNREADABLE`。
- CLI 境界の最終フォールバック：想定外の例外は `E_UNEXPECTED (type=<型名>)` と終了コード 1（メッセージ・トレースバックは出さない。握りつぶして正常終了しない）。
- 検証：合成秘密文字列を含む `BadStatusLine`・`IncompleteRead`・`OSError`・`RuntimeError`、不正 Parquet、書き込み失敗、破損 JSON、不正な設定ファイル（非 UTF-8 を含む）で、標準出力・標準エラー・取得記録に秘密文字列が現れないことを確認。

### 11.2 任意改善

| ID | 対応 | 内容 |
| --- | --- | --- |
| P01 | 対応 | `split_record.json` の `sampling.per_split` に、1 万・5 万・10 万それぞれの分割別件数・割合・除外前後の評価分母（valid・test）・0 件分割と不足の警告を記録。シード・閾値は変更しない |
| P02 | 対応 | 鍵は正確に 32 バイト・権限 0600・本人所有の通常ファイルのみ（リンク不可）。推薦用データがあるのに鍵がない場合は `K_MISSING_WITH_OUTPUTS` で停止し自動生成しない。**鍵紛失時の方針**：`processed/<revision>/rec/`（events.parquet・rec_stats.json）を利用者が明示的に削除してから `build-rec` を再実行すると新しい鍵で再作成される（仮名 ID は変わる。系列構造・件数は変わらない）。鍵・元 ID は出力しない |
| P03 | 対応 | manifest の `license_tag` = 設定の `license` を `validate_manifest` で検証（`M_LICENSE_MISMATCH`）、承認ファイルに `approved_license_tag` を追加しゲートで照合（`G_LICENSE_TAG`）。月別の選定ファイル数・容量・利用可能数と files・選定条件の一致も検証（`M_MONTH_STATS`／`M_SELECTION_MISMATCH`）。**承認対象ダイジェストは変更していない**（`9e27562e…dbe26c` のまま）。ライセンスは別の検証項目とした（理由：既存の承認依頼・ダイジェストを無効にしないため。ライセンス表記が変われば `approved_license_tag` との不一致で以前の承認が使えなくなる） |
| P04 | 対応 | 承認日時の形式・実在性・範囲を検証（`G_APPROVED_AT`）。承認ファイルは未承認のまま（`approved_license_tag = ""` を追加したのみ） |
| P05 | 対応 | `sequence_stats` で期待長 known／unknown／inconsistent を区別し、全系列を分母とする部分欠落率、期待長既知の系列を分母とする部分欠落率、期待長既知の系列の期待イベント数を分母とする欠落イベント率を別々に出力 |
| P06 | 文書化 | 下記 §11.3 |
| P07 | 対応 | CLI の `split` 出力と `eda.json` は `public_split_record()`（test の価格帯・カテゴリ分布を除く）を使い、内部の `split_record.json` のみ全項目を保持 |
| P08 | 対応 | §10（main `c261026` を読み取り専用で確認） |
| P09 | 対応 | R1-12 のとおり通信とローカル I/O を区別 |
| P10 | 対応 | R1-10 のとおり定義と集計対象を明記 |

### 11.3 メモリ・ディスク（P06）
- ピークメモリが増える箇所：(1) `build_rec_events` の全シャードのイベント結合・`group_by` による完全重複除去・ソート（取得シャードの全有効イベントを保持）、(2) `build_price_items` パス 1 の item_id ごとの部分集約の結合、(3) `event_eda` の商品・ユーザー・複合キー・属性変化の集合（シャードごとに縮約してから結合）、(4) `leakcheck` の推薦イベント全件の重複・順序検査と、元シャードの有効イベントの再抽出（Python の行リスト。系列サンプル照合用）。
- D2 での段階的な実測：1 シャード → 1 か月（2 シャード）→ 12 シャードの順に、各サブコマンドを `/usr/bin/time -l`（macOS）で実行し最大常駐メモリと処理時間を記録する。12 シャードの前に、1・2 シャードの結果から線形外挿して空きメモリと比較する。
- メモリ不足時：処理を停止（中途の生成物は原子的書き込みのため正式ファイルにならない）→ `sequence_fraction` を下げて系列単位で縮小（例 1.0 → 0.5 → 0.25）→ 最初から再実行。系列抽出率は `merrec.toml` に記録され、`rec_stats.json` にも `sequence_fraction` を出力する。抽出率を変えた場合は評価結果と併せて報告し、比較は同じ抽出率どうしで行う（ハッシュ抽出のため同じ抽出率・シードなら再現可能）。
- 推奨空きディスク 3 GiB は**推定値**（実データでは未計測。§7 の見積もりは取得計画書 §7）。合成データ（3,000 商品・2,411 イベント）の生成物は数 MB で、実データの性能は測定していない。

### 11.4 既存テストの変更
既存 153 件（ML-00 の 73 件 + D1 の 80 件）はすべて維持し通過している。R1 の仕様変更に合わせて、D1 の既存テスト 2 件の**前提条件**を変更した（検査の強さは下げていない）：
- `test_stale_partial_file_is_not_adopted`：取得記録がない状態の途中ファイルは R1-06 で停止対象になったため、前回の失敗で記録がある状態の途中ファイルを破棄することを確認する形にした（記録がない場合の停止は新規テスト）。
- `test_cumulative_budget_includes_previous_runs`：R1-06 で記録の内部整合性を検査するため、累積だけを書き換える代わりに累積・実行履歴・直近受信量を整合させて書き換える形にした。
- テスト用のフェイク応答（`helpers.FakeResponse`）は、長さ不明の応答を chunked（`Transfer-Encoding` と `chunked` 属性を持つ）として表すようにした。
