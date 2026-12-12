# アーキテクチャ・並列開発の設計（ARCH-01 / ARCH-01-R1）

> 関連: [api-contract.md](api-contract.md)（API 契約）・[database-schema.md](database-schema.md)（DB）・[openapi.yaml](openapi.yaml)（機械可読な契約）・
> [scripts/README.md](scripts/README.md)（契約検証スクリプト）
>
> 区分: **【確定】** 依頼で確定済み／既存実装／全体管理側が承認済み、**【暫定】** AI・ML の結果に依存、**【要判断】** 全体管理側の判断が必要（§12）。

## 1. システム構成【確定】

```
[Vercel] React ──(Firebase JS SDK でログイン → ID トークン取得)
    │  Authorization: Bearer <ID Token>
    ▼
[Cloud Run] FastAPI ──▶ Firebase Admin SDK（ID トークンの署名検証。公開鍵の取得のみ）
    │   │   │
    │   │   └──▶ Google Cloud Storage（非公開バケット。アップロード・削除・署名付き URL の発行）
    │   └──────▶ Vertex AI Gemini（説明文生成）
    ▼
[Cloud SQL] PostgreSQL 16（Alembic で管理）
    ＋ 学習済みモデル（ml/ で学習 → backend で読み込み・推論のみ）

[ブラウザ] ──(署名付き URL, 15 分)──▶ GCS（公開可能な商品に紐付いた画像だけ）
```

| 項目 | 方針 |
| --- | --- |
| 認証 | Firebase Authentication。サーバーは ID トークンを検証し、検証済みトークンの `uid` だけを使う（[api-contract.md §1.2](api-contract.md#12-認証マトリクス)） |
| 画像の保存 | **非公開の GCS バケット**。DB にはオブジェクト名（`storage_key`）だけを保存する |
| 画像のアップロード | FE → **FastAPI（multipart）** → Pillow で検証・再エンコード → GCS |
| 画像の配信 | **公開可能な商品に紐付いた画像だけ**を、レスポンスのたびに発行する **V4 署名付き URL（GET のみ、15 分）** で配信。発行時に商品の公開範囲を確認する。署名付き URL は DB に保存しない |
| 未紐付け画像 | 第三者に公開しない。API レスポンスに URL を含めない。出品前のプレビューは FE のローカルファイルを使う |
| 署名付き URL の発行方法 | Cloud Run にサービスアカウントキーを置かず、IAM の `signBlob` を使って署名する構成を **INFRA-01 で検証**する |
| 決済 | 擬似購入（実決済なし） |
| ページネーション | limit / offset |

> 署名付き URL の制約: 発行済みの URL は、商品の公開状態が変わっても有効期限（最長 15 分）までは利用できる。
> FE は期限切れ時に元のリソースを再取得する（[api-contract.md §2.1](api-contract.md#21-画像-url署名付き-url)）。

---

## 2. レイヤー構成（CLAUDE.md §3 に準拠）

```
routers/ ──▶ services/ ──▶ repositories/ ──▶ models/（SQLAlchemy）
   │            │      └──▶ integrations/（firebase / storage / gemini / ml）
   │            └─ db.commit() はここだけ
   └─ schemas/（Pydantic。ORM をそのまま返さない）
dependencies/（DbSession・認証）
```

- router: 入出力の受け渡しのみ。DB を使うエンドポイントは `def`（同期）。
- services: 権限確認・状態遷移・トランザクション境界（`commit`）・更新件数の確認・`IntegrityError` → 業務エラーの変換。
- repositories: `select` / `add` / `flush` / 条件付き UPDATE・DELETE。commit しない。
- integrations: 外部サービス。テストでは `app.dependency_overrides` で差し替える。

---

## 3. ファイル配置と担当範囲【確定】

**1 ファイルの担当は 1 タスク**とし、他タスクのファイルは編集しない（必要なら担当タスクに依頼する）。

| ファイル | 担当 | 内容 |
| --- | --- | --- |
| `app/models/enums.py` | DB-01 | `ItemCondition` / `ItemStatus` / `TransactionStatus`（StrEnum） |
| `app/models/user.py`, `category.py`, `item.py`, `item_image.py`, `transaction.py`, `image_upload.py` | DB-01 | ORM モデル |
| `app/models/__init__.py` | DB-01 のみ | モデルの import |
| `migrations/versions/<初期>.py` | DB-01 のみ | 初期マイグレーション（全テーブル＋カテゴリ初期データ）。**唯一の revision** |
| `tests/test_migration_postgres.py`（名称は DB-01 が決定） | DB-01 | 実 PostgreSQL 16 での検証（§9.1） |
| `app/schemas/common.py` | DB-01 | `UtcDatetime`、`UserPublic`、`PaginationParams`。以後の変更は事前調整 |
| `app/config.py`（追記のみ） | DB-01 | 新しい設定項目（§7）を**まとめて 1 回で追加** |
| `backend/.env.example`（追記のみ） | DB-01 | 新しい環境変数のプレースホルダー |
| `app/integrations/firebase.py` | BE-02（前半 PR） | Firebase Admin SDK の初期化・`verify_id_token` のラッパー・例外の分類 |
| `app/dependencies/auth.py` | BE-02（前半 PR） | `FirebaseUid`・`CurrentUser`・`OptionalCurrentUser`（§4.1） |
| `app/repositories/users.py` | BE-02（前半 PR で `get_by_firebase_uid` のみ、後半で追加） | ユーザーの DB アクセス |
| `app/routers/users.py`, `services/users.py`, `schemas/users.py` | BE-02（後半 PR） | U1〜U4 |
| `app/integrations/storage.py` | BE-03（前半 PR） | GCS へのアップロード・削除・署名付き URL の発行（§4.3） |
| `app/services/image_processing.py` | BE-03 | Pillow による検証・再エンコード |
| `app/routers/items.py`, `routers/categories.py`, `routers/images.py` | BE-03 | I1〜I7、U5 |
| `app/services/items.py`, `services/images.py`, `repositories/items.py`, `repositories/categories.py`, `repositories/images.py`, `schemas/items.py`, `schemas/images.py` | BE-03 | 商品・画像 |
| `backend/scripts/cleanup_images.py` | BE-03 | 期限切れ・孤立画像の回収（確認モードが既定。優先度低） |
| `app/routers/transactions.py`, `services/transactions.py`, `repositories/transactions.py`, `schemas/transactions.py` | BE-04 | T1〜T6 |
| `tests/test_transactions_postgres.py`（名称は BE-04 が決定） | BE-04 | 実 PostgreSQL 16 での同時実行テスト（§9.2） |
| `app/routers/ai.py`, `services/ai_description.py`, `schemas/ai.py` | AI-01 | M1 |
| `app/routers/price_prediction.py`, `services/price_prediction.py`, `integrations/price_model.py`, `schemas/price_prediction.py` | ML-01 | M2 |
| `app/routers/similar_items.py`, `services/similar_items.py`, `integrations/similarity_model.py` | ML-02 | M3（レスポンスは BE-03 の `ItemSummaryPage` を import） |
| `ml/src/train_price.py` 等 | ML-01 / ML-02 | 学習（`ml/` 配下） |
| `app/routers/__init__.py` | 各タスク | §6 のルールで import と `include_router` を追加 |
| `requirements.txt` | 各タスク | §6・§8 のルールで追記 |
| `docs/*.md`, `docs/openapi.yaml`, `docs/scripts/` | ARCH（各タスクは担当 API の節のみ） | 契約を変える場合は事前承認のうえ、同じ PR で更新し、`docs/scripts/check_contract.py` を通す |
| GCS バケット・IAM・Cloud Run の環境変数・Firebase の設定 | **INFRA-01** | §7・§11.1。他のタスクはクラウドの設定を変更しない |
| フロントエンド（別リポジトリ） | FE-02〜FE-05 | §5 の API を使用 |

### 共通ファイルの変更ルール
- `app/main.py`・`errors.py`・`middleware.py`・`safe_logging.py`・`openapi.py`・`db.py`・`dependencies/db.py` は**変更しない**（本設計はこれらの変更なしで実装できる）。

---

## 4. 共通インターフェース【確定】

### 4.1 認証（BE-02 前半 PR が提供）

```python
# app/dependencies/auth.py
FirebaseUid = Annotated[str, Depends(get_firebase_uid)]
#   x-auth: registration（U1 専用）。検証済みトークンの uid。users 未登録でも可

CurrentUser = Annotated[User, Depends(get_current_user)]
#   x-auth: required。登録済みユーザー（app.models.User）。未登録は 403 user_not_registered

OptionalCurrentUser = Annotated[User | None, Depends(get_optional_current_user)]
#   x-auth: optional。ヘッダーなし → None。ヘッダーがあり不正 → 401。有効だが未登録 → 403
```

- 振る舞いは [api-contract.md §1.2・§1.3](api-contract.md#12-認証マトリクス) の認証マトリクスに従う。
- 依存関数は `def`（同期）。`CurrentUser` は `DbSession` を使い、同じリクエストの Session を共有する。
- **テスト**: 他タスクは Firebase を呼ばず、`app.dependency_overrides[get_current_user] = lambda: user` で差し替える。

### 4.2 共通スキーマ（DB-01 が提供）

```python
# app/schemas/common.py
UtcDatetime = Annotated[datetime, AfterValidator(to_utc)]   # 出力を UTC（"…Z"）に正規化

class UserPublic(BaseModel):          # 公開ユーザー情報（firebase_uid を含めない）
    id: UUID
    display_name: str
    created_at: UtcDatetime

class PaginationParams(BaseModel):    # Depends で受ける limit / offset
    limit: int = Field(20, ge=1, le=100)
    offset: int = Field(0, ge=0, le=10000)
```

- ページのレスポンスは具体的なクラス（`ItemSummaryPage`、`TransactionPage`）で定義する（ジェネリクスだとコンポーネント名が openapi.yaml と一致しない）。
- **Pydantic のクラス名 = openapi.yaml のコンポーネント名**とする。

### 4.3 画像ストレージ（BE-03 前半 PR が提供）

```python
# app/integrations/storage.py
class ImageStorage(Protocol):
    def upload(self, storage_key: str, data: bytes, content_type: str) -> None: ...   # if_generation_match=0
    def delete(self, storage_key: str) -> None: ...
    def signed_url(self, storage_key: str) -> str: ...   # V4・GET・15 分（5 分までキャッシュ可）

ImageStorageDep = Annotated[ImageStorage, Depends(get_image_storage)]
```

- BE-04（取引のサムネイル）・ML-02（類似商品）は `ImageStorageDep.signed_url` を使う。**公開範囲の確認は呼び出し側（services）の責務**
  （[api-contract.md §2.1](api-contract.md#21-画像-url署名付き-url) の表）。
- **署名付き URL をキャッシュから取得する場合も、リクエストごとに商品の現在の公開状態と閲覧権限を確認し、閲覧可能な場合のみ URL を返す。** キャッシュは署名処理の結果（storage_key → URL）だけを再利用するもので、閲覧可否の判断には使わない。BE-03・BE-04・ML-02 で共通して遵守する。
- キャッシュを導入するかどうかの最終判断は INFRA-01（署名付き URL の発行時間の計測）に委ねる。導入しない場合も上記の確認は同じ。
- テストでは `app.dependency_overrides[get_image_storage]` でフェイク（メモリ上の dict と固定 URL）に差し替える。
- GCS の例外は型名・分類だけをログに出し、503 `storage_unavailable` に変換する。

### 4.4 Enum
`app/models/enums.py` の StrEnum を Pydantic スキーマでもそのまま使う。

---

## 5. 開発フェーズと依存関係【確定】

```mermaid
flowchart LR
    ARCH[ARCH-01 契約確定] --> DB01[DB-01 モデル・初期マイグレーション・共通スキーマ・設定]
    ARCH --> INFRA[INFRA-01 GCS・IAM・署名付き URL の検証・Firebase]
    ARCH --> FE[FE-02〜FE-05 モックで開発]
    DB01 --> BE02a[BE-02 前半: 認証依存関数]
    DB01 --> BE03a[BE-03 前半: storage.py]
    BE02a --> BE02b[BE-02 後半: ユーザー API]
    BE02a --> BE03[BE-03 商品・画像]
    BE03a --> BE03
    BE02a --> BE04[BE-04 購入・取引]
    BE03a --> BE04
    BE02a --> AI01[AI-01 説明文生成]
    BE02a --> ML01[ML-01 価格予測 API]
    BE03 --> ML02[ML-02 類似商品 API]
    INFRA -. 実環境での結合 .-> BE03
```

| フェーズ | タスク | 開始条件 | マージ条件（抜粋） |
| --- | --- | --- | --- |
| 0 | ARCH-01 | — | 本書・契約検証スクリプトの合格 |
| 1 | DB-01 | ARCH-01 マージ | **実 PostgreSQL 16 での検証（§9.1）** |
| 1 | INFRA-01 | ARCH-01 マージ | 非公開バケット・最小権限・キーなしの署名付き URL の発行を確認 |
| 1 | FE-02〜FE-05 | ARCH-01 マージ | openapi.yaml を元にモック（MSW 等）で開発。結合は BE のマージ後 |
| 2 | BE-02 前半 / BE-03 前半 | DB-01 マージ | 単独でアプリ起動・テストが通る（下記） |
| 3 | BE-02 後半 / BE-03 / BE-04 / AI-01 / ML-01 | BE-02 前半（BE-03・BE-04 は BE-03 前半も） | BE-04 は **実 PostgreSQL 16 での同時実行テスト（§9.2）** |
| 3 | ML-02 | BE-03（`ItemSummaryPage`）、ML-00 | — |

### 先行 PR の範囲（それ単独でアプリの起動とテストが成立すること）

| PR | 含めるもの |
| --- | --- |
| BE-02 前半 | `integrations/firebase.py`、`dependencies/auth.py`、`repositories/users.py`（`get_by_firebase_uid` のみ）、`firebase-admin` の依存追加、認証マトリクスの単体テスト（匿名・不正・期限切れ・未登録・登録済み・基盤障害） |
| BE-03 前半 | `integrations/storage.py`（Protocol・GCS 実装・フェイク）、`google-cloud-storage` の依存追加、単体テスト |

- Firebase・GCS の設定がない環境でもアプリが起動すること（クライアントは初回利用時に初期化し、未設定なら 503）。

| FE タスク | 使う API |
| --- | --- |
| FE-02 認証 | U1, U2, U3（全 API に Bearer を付与、401 時のトークン再取得、409 時の `GET /api/me` 確認） |
| FE-03 一覧・検索・詳細 | I1, I2, I6, U4, U5, M3（画像 URL の期限切れ時の再取得） |
| FE-04 出品 | I3, I4, I5, I6, I7（ローカルプレビュー）, M1, M2 |
| FE-05 マイページ・購入・取引 | U2, U5, T1〜T6（`expected_price` 必須送信、通信障害時の復旧フロー） |

---

## 6. 共有ファイルの競合管理【確定】

| ファイル | ルール |
| --- | --- |
| `app/models/__init__.py`・`migrations/versions/` | DB-01 のみ変更 |
| `app/config.py`・`.env.example` | DB-01 が承認済みの設定を一括追加。追加が必要になったら事前承認のうえ、担当を決めて追記 |
| `app/schemas/common.py` | DB-01 が作成。以後の変更は事前調整 |
| `app/routers/__init__.py` | **import 文と `api_router.include_router(...)` をセットで追加**する。競合を解消するときは、同じルーターの import・登録が 1 回ずつであることを確認する |
| `requirements.txt` | **パッケージごとに担当を決める**（§8）。同じパッケージの定義は 1 行だけ（バージョン固定 `==`）。他タスクが担当するパッケージを追加・変更しない。アルファベット順 |
| `docs/openapi.yaml`・`docs/*.md` | 契約変更は事前承認。担当 API の節だけを変更する |

### 統合確認（マージ担当: 全体管理側）
依存関係やルーターを変更した PR をマージする前に、次を確認する。

```bash
cd backend
pip install -r requirements-dev.txt && pip check        # 依存の衝突がない
grep -vE '^\s*(#|$|-r)' requirements.txt | sed -E 's/[<>=!~\[].*//' | sort | uniq -d   # 何も出力されない（重複なし）
ruff check . && pytest -q
python -c "from app.main import app; r=[(m,x.path) for x in app.routes for m in getattr(x,'methods',[])]; assert len(r)==len(set(r)), 'duplicate route'"
```

- `firebase-admin` は推移的に `google-cloud-storage` に依存するため、BE-03 が固定するバージョンと衝突しないことを `pip check` で確認する。

---

## 7. 環境変数【確定（値は INFRA-01）】

`config.py` への追加は DB-01 がまとめて行う。**`.env.example` にはプレースホルダーのみ**を書く。

| 変数 | 用途 | 既定 / 例 | 使用 |
| --- | --- | --- | --- |
| `FIREBASE_PROJECT_ID` | ID トークンの `aud` / `iss` 検証 | 未設定なら `GOOGLE_CLOUD_PROJECT` を使う | BE-02 |
| `GCS_BUCKET_NAME` | 商品画像の非公開バケット | `your-image-bucket` | BE-03 |
| `GCS_SIGNING_SERVICE_ACCOUNT` | 署名付き URL の署名に使うサービスアカウントのメール | 未設定なら実行環境の認証情報から取得【暫定: INFRA-01 の検証結果で要否を確定】 | BE-03 |
| `IMAGE_SIGNED_URL_TTL_SECONDS` | 署名付き URL の有効期限 | `900`（15 分。60〜3600） | BE-03 |
| `ML_MODEL_DIR` | 学習済みモデルの配置先 | `ml/models`【暫定】 | ML-01 / ML-02 |

- 公開バケットを使わないため、ARCH-01 で提案した `IMAGE_PUBLIC_BASE_URL` は**廃止**した。
- 画像のサイズ・画素数・件数・有効期限の上限は環境で変える必要がないため、コード上の定数にする。
- Firebase の検証には公開鍵の取得だけが必要で、サービスアカウントキーは不要。

---

## 8. 依存パッケージの追加【確定】

| パッケージ | 追加先 | 担当 | 理由 |
| --- | --- | --- | --- |
| `firebase-admin` | requirements.txt | BE-02（前半 PR） | ID トークンの検証 |
| `google-cloud-storage` | requirements.txt | BE-03（前半 PR） | GCS への保存・削除・署名付き URL |
| `python-multipart` | requirements.txt | BE-03 | FastAPI で `UploadFile` を受けるのに必須 |
| `Pillow` | requirements.txt | BE-03 | 画像の検証・再エンコード・メタデータ除去（S1） |
| `scikit-learn` / `lightgbm` / `joblib` 等 | requirements.txt | ML-01（ML-02 が同じパッケージを使う場合も ML-01 が定義） | 推論。具体的なパッケージは ML-00 の結果で決定【暫定】 |
| `openapi-spec-validator` 等 | `docs/scripts/requirements.txt` | ARCH | 契約検証専用（本番依存に含めない） |

---

## 9. テスト方針【確定】

- 外部サービス（本番 DB・Gemini・Firebase・GCS）に接続しない。認証・ストレージ・ML は `dependency_overrides` でフェイクに差し替える。
- 権限テストは「匿名」「不正トークン」「未登録」「本人」「他人」の各パターンを、認証マトリクスに従って確認する。
- **SQLite（通常の CI）だけの検証では、DB-01 と BE-04 のマージ条件を満たさない。** SQLite は PostgreSQL の行ロック・同時 UPDATE の挙動・
  CHECK や部分インデックスの細部を再現しないため。
- 実 PostgreSQL の検証は、**隔離されたローカル環境**（共有の docker compose DB とは別の使い捨てコンテナ・別ポート・ボリュームなし。
  既存の `MIGRATION_TEST_PG_PORT` と同じ方式）で行い、**本番 DB は使用しない**。通常の `pytest -q` では skip してよいが、
  **PR に実行コマンドと結果を記載する**。

### 9.1 DB-01 の実 PostgreSQL 検証（マージ前必須）
[database-schema.md §10.1](database-schema.md#101-db-01-の検証要件マージ前必須) の 12 項目
（upgrade head・downgrade・再 upgrade・永続化・`Base.metadata` との整合性・FK・CHECK・UNIQUE・部分一意インデックス・単一 head・制約名・初期データ）。

### 9.2 BE-04 の実 PostgreSQL 同時実行テスト（マージ前必須）

複数の接続（スレッド＋別 Session、またはバリア同期）で同時に実行し、次を確認する。

| # | 同時操作 | 期待結果 |
| --- | --- | --- |
| 1 | 異なる 2 人による購入 | 201 が 1 件、409 `item_not_purchasable` が 1 件。有効な取引は 1 件 |
| 2 | 同じ購入者の二重購入 | 有効な取引は 1 件 |
| 3 | 値上げと購入（`expected_price` は旧価格） | 旧価格での取引が作られない（409 `price_changed` か、値上げ前に購入が確定） |
| 4 | 出品取り消しと購入 | 両方は成功しない |
| 5 | 発送とキャンセル | 一方だけ成功。発送が勝った場合、商品は `reserved` のまま |
| 6 | 二重キャンセル | 1 件だけ成功。商品 `listed`・取引 `cancelled` で矛盾しない |
| 7 | キャンセル後の再購入 | 新しい有効な取引を 1 件作成できる |
| 8 | 古い（キャンセル済みの）取引 ID への完了・キャンセル | 409。再購入後の商品状態・取引に影響しない |
| 9 | 取引 INSERT の失敗（制約違反を意図的に発生） | 商品の `reserved` が rollback される |
| 10 | 完了とキャンセル（同じ取引） | 状態の不変条件（[database-schema.md §7.5](database-schema.md#75-状態遷移)）が保たれる |

### 9.3 BE-03 の画像テスト（マージ前に推奨）
不正画像・破損画像・サイズ超過・画素数超過・アニメーション画像・EXIF の除去と向きの反映・同一画像の同時紐付け・
期限切れ画像の紐付け拒否・20 件の上限（同時アップロードを含む。行ロックの確認は実 PostgreSQL）・GCS 障害時の補償削除。

---

## 10. OpenAPI 契約の管理【確定】

- `docs/openapi.yaml` を設計上の正とし、FE はこれを元に型・モックを作る。
- **契約検証スクリプト** `docs/scripts/check_contract.py` で、構文・例・Markdown との対応・認証マトリクス・既存エラーモデル・
  ヘルスチェック・確定／暫定の区別を検証する（[scripts/README.md](scripts/README.md)）。契約を変える PR は必ず実行し、結果を PR に記載する。
- 実装後の FastAPI 生成 OpenAPI（`app.openapi()`）との照合は、業務 API の実装後に追加する（パス・メソッド・ステータスコード・
  コンポーネント名・プロパティ名・必須項目を比較）。今回は CI のワークフローを変更しない。
- ルーターには `response_model`・`status_code`・`responses=error_responses(...)` を必ず付ける。

---

## 11. セキュリティ設計【確定】

| 要件 | 設計 |
| --- | --- |
| UID は検証済みトークンから | `verify_id_token` の結果の `uid` のみを使う |
| 認証の要否 | 認証マトリクス（不要・任意・必須・登録）を全 API に定義し、OpenAPI の `x-auth`・security・401/403/503 と一致させる |
| 401 の `WWW-Authenticate` | `Bearer realm="api"`（ヘッダーなし）／`Bearer realm="api", error="invalid_token"`（不正・期限切れ等） |
| トークン失効 | 初期実装は失効確認を省略。明示的に失効したトークンを有効期限まで受理し得る（制約として明記） |
| 公開プロフィールに内部認証情報なし | `UserPublic` / `UserMe` に `firebase_uid` を含めない |
| 自分の商品を購入できない／販売中のみ購入可 | 条件付き UPDATE の `seller_id <> :buyer_id AND status = 'listed'` |
| 二重購入防止 | 条件付き UPDATE（行ロック）＋ 部分一意インデックス |
| 価格はサーバーで確定 | 取引価格は `UPDATE … RETURNING price` の値。`expected_price` は同一トランザクション内の照合だけに使う |
| 取引は当事者のみ閲覧 | 当事者以外は 404。一覧は `buyer_id = 自分 OR items.seller_id = 自分` で絞り込む（`item_id` 指定時も同じ） |
| 状態遷移の権限 | 発送=出品者、完了=購入者、キャンセル=当事者（発送前のみ）。更新件数が 1 でなければ後続の更新をしない |
| 他人の画像を紐付けられない | `DELETE image_uploads WHERE uploader_id = 自分 …`。失敗理由を区別しない 400 `invalid_image` |
| 画像のサイズ・形式・件数制限 | 入力・保存後とも 5 MiB、JPEG/PNG/WebP（Pillow でデコードして判定。MPO 形式の JPEG は主画像のみ保存）、2,000 万画素、アニメーション拒否、未紐付け 20 件（ユーザー行に `FOR NO KEY UPDATE`）、1 商品 5 枚 |
| 画像のメタデータ | EXIF Orientation を反映してから再エンコードし、EXIF・位置情報等を除去 |
| 画像の公開範囲 | 非公開バケット。署名付き URL は公開可能な商品の画像だけに発行。未紐付け画像は URL を返さない |
| 内部診断情報を返さない | 既存の `AppError` / 422 サニタイズ / 500 変換を使う。GCS・Firebase・Gemini の例外は型名と分類のみログに出し、固定文言を返す |
| 存在の秘匿 | withdrawn 商品・他人の取引は 404。画像 ID の失敗理由は区別しない。`item_id` での取引の絞り込みは結果 0 件で返す |
| AI の費用 | 認証必須・出力トークン上限・タイムアウト・ユーザー別・サービス全体の回数制限（429、§11.3） |

### 11.1 GCS の権限（INFRA-01 が設定）
- 画像用の**専用バケット**を作成し、公開アクセス防止（Public Access Prevention）と均一なバケットレベルのアクセスを有効にする。
- Cloud Run のサービスアカウントには、**対象バケットに限定して**、オブジェクトの作成・取得・削除に必要な権限だけを付与する
  （事前定義ロールで過大になる場合は INFRA-01 で最小のロールを選定）。プロジェクト全体のストレージ権限は付与しない。
- キーなしで署名するため、サービスアカウント自身に対する `iam.serviceAccounts.signBlob`（`roles/iam.serviceAccountTokenCreator` 相当）が必要になる見込み。INFRA-01 で検証する。
- 孤立オブジェクトの回収（オブジェクトの一覧取得）は管理者の認証情報で実行し、Cloud Run のサービスアカウントには一覧の権限を必須としない。

### 11.2 既知の制約（今回は対応しない）
- 退会・データ削除。
- AI 以外のレート制限（画像アップロードは 20 件の上限で抑える）。

### 11.3 AI 説明文生成の利用枠（AI-01-L）

複数インスタンスで PostgreSQL の `ai_usage_events` を共有する。既定値と環境変数は [API 契約 §7 M1](api-contract.md) を参照。リクエスト回数によって費用を抑制するが、金額そのものの上限は保証しない。

1. 認証・入力・カテゴリ検証を済ませる。ここでの失敗は利用枠を消費しない。
2. `READ COMMITTED` のトランザクションで全インスタンス共通のキーに対して `pg_advisory_xact_lock` を取得する。取得後の DB 時刻を基準に、ユーザーの直近 60 秒・UTC 当日とサービス全体の UTC 当日の件数を確認する。
3. 上限に達していれば履歴を追加せず、429 `rate_limit_exceeded` と `Retry-After` を返す。全枠に空きがあれば履歴を 1 行追加してコミットする。
4. コミット成功を確認してから Gemini を呼び出す。呼び出し中は DB ロックを保持しない。DB 障害時やコミット結果が不明な場合は Gemini を呼び出さず、確保済みの可能性がある枠を返却しない。確保後の Gemini エラーでも原則返却しない。

---

## 12. 全体管理側の判断が必要な事項

ARCH-01-R1 の作業中に見つかった、承認済み仕様の範囲外の事項。いずれも設計書に記載済み。**R1-2・R1-3・R1-4・R1-7 は承認済み（確定）**、
それ以外は推奨案・暫定であり、変更する場合は設計書を修正する。

| # | 事項 | 状態・推奨（記載済みの案） | 影響 |
| --- | --- | --- | --- |
| R1-1 | 署名付き URL の発行コスト。キーなし署名は URL ごとに IAM `signBlob` を呼ぶため、一覧（最大 100 件）でレイテンシが増える | サーバー内で同じ画像の URL を最長 5 分キャッシュ（FE が受け取る URL の残りは最短 10 分。キャッシュから取得する場合もリクエストごとに公開状態と閲覧権限を確認）。導入の最終判断は INFRA-01。INFRA-01 で一覧 20 件の応答時間を計測し、許容できなければ代替案（バックエンド経由の配信等）を再検討 | BE-03・BE-04・ML-02・INFRA-01 |
| R1-2 | 画像エラーのコード名とステータスの割り当て（413: サイズ・画素数、415: 形式・破損・アニメーション） | **承認済み（確定）**: [api-contract.md §1.5](api-contract.md#15-エラーコード一覧) の 413・415 と各エラーコード | BE-03・FE-04 |
| R1-3 | multipart のリクエスト全体の上限 6 MiB（`Content-Length` によらず受信中の実データ量で制限） | **承認済み（確定）**: multipart 全体 6 MiB・入力画像 5 MiB・保存後画像 5 MiB、実際の受信データ量に基づく制限 | BE-03 |
| R1-4 | 処理中の DB 接続障害は 500 のまま（503 に変換しない） | **承認済み（確定）**: 既存共通基盤の挙動を維持（ARCH-R15。503 に変換する場合は共通基盤の変更として別途承認） | 全 BE・FE |
| R1-5 | 取引一覧で、取り消し済み商品のサムネイルは出品者以外に `null` | 採用（公開範囲の確認の帰結） | BE-04・FE-05 |
| R1-6 | 認証不要の API に `Authorization` ヘッダーが付いていても検証しない | 採用（認証マトリクスのとおり） | 全 BE |
| R1-7 | AI の利用上限と 429 | 承認済み（§11.3、API 契約 M1） | AI-01・FE-04 |
| R1-8 | `GCS_SIGNING_SERVICE_ACCOUNT` の要否 | INFRA-01 の検証結果で確定 | DB-01（設定追加）・INFRA-01 |
| R1-9 | 契約検証スクリプトの CI への組み込み | 今回は行わない。業務 API の実装後、FastAPI 生成 OpenAPI との照合と合わせて検討 | CI |
