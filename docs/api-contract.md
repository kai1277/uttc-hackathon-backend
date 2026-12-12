# API 契約（ARCH-01 / ARCH-01-R1）

> 機械可読な契約は [openapi.yaml](openapi.yaml)。本書はその説明・業務ルール・異常系を補足する。
> 両者が食い違う場合は報告して修正する（`docs/scripts/check_contract.py` で主要な対応を機械的に検証する）。
> 関連: [architecture.md](architecture.md)・[database-schema.md](database-schema.md)

## 0. 凡例

| 表記 | 意味 |
| --- | --- |
| **【確定】** | ARCH-01 の依頼で確定済み、既存実装（BE-01 / BE-01-H）、または全体管理側が承認済み（A1〜A13・S1・ARCH-01-R1 の確定仕様） |
| **【暫定】** | AI・ML の結果（ML-00 等）に依存し、後で変わり得る仕様。OpenAPI では `x-contract-status: provisional` |
| **【要判断】** | ARCH-01-R1 で新たに見つかった、全体管理側の判断が必要な事項（[architecture.md §12](architecture.md#12-全体管理側の判断が必要な事項)） |

エンドポイントの ID（U1〜U5・I1〜I7・T1〜T6・M1〜M3）と、承認項目の ID（A1〜A13・S1・D1〜D10）は別物です。

---

## 1. 共通仕様【確定】

### 1.1 基本
- REST / JSON（`Content-Type: application/json; charset=utf-8`）。画像アップロードのみ `multipart/form-data`。
- 業務 API は `/api` 配下。ヘルスチェック（`/health`、`/health/db`、`/health/gemini`）は既存のまま変更しない。
- フィールド名は `snake_case`。ID は UUID 文字列。
- 日時は UTC の ISO 8601 で `Z` 付き（例: `"2026-12-12T03:15:00Z"`。小数秒が付く場合がある）。
- 金額は日本円の整数。価格はすべて 1〜9,999,999。
- 値がない任意項目はキーを省略せず `null` を返す。
- リクエストの未知のフィールドは拒否する（`extra="forbid"` → 422 `extra_forbidden`）（A12）。
- 文字列の入力は前後の空白（全角スペース・タブを含む）を除去してから長さを検証する。

### 1.2 認証マトリクス

各 API は次の 4 種類のいずれか。OpenAPI では `x-auth`（`none` / `optional` / `required` / `registration`）で示す。

| 状況 | 不要（none） | 任意（optional） | 必須（required） | 登録（registration: U1 のみ） |
| --- | --- | --- | --- | --- |
| `Authorization` ヘッダーなし | 許可（匿名） | 匿名として許可 | 401 | 401 |
| ヘッダーあり・`Bearer` 以外の方式／トークンが空 | **認証処理を行わない**（ヘッダーを無視） | 401 | 401 | 401 |
| 不正・期限切れのトークン | 同上 | 401 | 401 | 401 |
| 有効なトークン・`users` 未登録 | 同上 | 403 `user_not_registered` | 403 `user_not_registered` | 登録できる（201） |
| 有効なトークン・登録済み | 同上 | 本人として扱う | 許可 | 409 `user_already_exists` |
| 認証基盤の障害（公開鍵の取得失敗・未設定） | 影響なし | 503 `auth_unavailable` | 503 `auth_unavailable` | 503 `auth_unavailable` |

- Firebase UID は**検証済みトークンの `uid` だけ**から取得する。ボディ・クエリの UID は受け付けない。
- 任意認証では、`HTTPBearer(auto_error=False)` の戻り値だけでなく **`Authorization` ヘッダーの有無そのもの**を確認し、
  「ヘッダーなし（匿名）」と「ヘッダーはあるが不正（401）」を区別する。
- Cookie は使わない（CSRF の対象外）。トークンをログに出さない。

### 1.3 トークン検証と 401 / 503

初期実装は通常の ID トークン検証（`firebase_admin.auth.verify_id_token(token)`、`check_revoked=False`）を行う。

| 区分 | 例外（firebase-admin） | HTTP | `error.code` | `WWW-Authenticate` | ログの分類 |
| --- | --- | --- | --- | --- | --- |
| ヘッダーなし（必須・登録） | — | 401 | `unauthorized` | `Bearer realm="api"` | `missing` |
| 方式不正・空 | — | 401 | `unauthorized` | `Bearer realm="api", error="invalid_token"` | `malformed` |
| 期限切れ | `ExpiredIdTokenError` | 401 | `unauthorized` | 同上 | `expired` |
| 署名不正・形式不正・`aud`/`iss` 不一致 | `InvalidIdTokenError` | 401 | `unauthorized` | 同上 | `invalid` |
| 明示的な失効・無効化（失効確認を有効にした場合のみ発生） | `RevokedIdTokenError` / `UserDisabledError` | 401 | `unauthorized` | 同上 | `revoked` |
| 認証基盤の障害 | `CertificateFetchError`、プロジェクト ID 未設定 | 503 | `auth_unavailable` | なし | `unavailable` |

- レスポンスの本文は区分によらず固定文言（「認証が必要です」「認証情報が無効です。再度ログインしてください」）。
  期限切れ・署名不正などの区別は**ログの分類だけ**に出し、例外メッセージ・トークンは出さない。
- **制約（失効確認の省略）**: 失効確認のための追加の問い合わせを行わないため、**明示的に失効させたトークン（パスワード変更・強制ログアウト等）も、
  そのトークンの有効期限（最長 1 時間）までは受理し得る**。ハッカソンの範囲では許容する。必要になれば `check_revoked=True` に切り替える（毎回 Firebase への通信が発生する）。
- 実装: 401 は `HTTPException(401, detail=固定文言, headers={"WWW-Authenticate": …})` を送出し、既存の `_http_exception_handler` で
  共通形式に変換する（ヘッダーは維持される）。503 は `ServiceUnavailableError(code="auth_unavailable")`。共通基盤の変更は不要。
- FE は 401 を受けたら `getIdToken(true)` で更新して 1 回だけ再試行し、それでも 401 ならログイン画面へ遷移する。

### 1.4 エラー形式（既存実装）

```json
{"error": {"code": "not_found", "message": "商品が見つかりません", "details": null}}
```

- `code`: 機械可読な snake_case。FE はこれで分岐する。
- `message`: 画面に表示してよい日本語。内部診断情報（例外メッセージ・SQL・上流 API のエラー・入力値）を含めない。
- `details`: 配列・オブジェクト・`null`（キーは常に存在）。
- 422（`validation_error`）の `details` は `[{"loc": [...], "type": "...", "msg": "..."}]`（入力値は含まない）。
- 想定外の例外は 500 `internal_error`（固定文言）。

### 1.5 エラーコード一覧

| HTTP | code | 意味 |
| --- | --- | --- |
| 400 | `bad_request` | 汎用の不正リクエスト |
| 400 | `invalid_image` | 画像 ID が存在しない・他人の・期限切れ・使用済み・他の商品のもの（理由は区別しない） |
| 400 | `invalid_category` | `category_id` が存在しない |
| 401 | `unauthorized` | 認証なし・トークン無効（§1.3） |
| 403 | `forbidden` | 権限なし（他人の商品の編集、購入者による発送など） |
| 403 | `user_not_registered` | トークンは有効だが `users` 未登録 |
| 403 | `cannot_purchase_own_item` | 自分の商品を購入しようとした |
| 404 | `not_found` | 対象が存在しない、または閲覧権限がない（存在を隠す） |
| 405 | `method_not_allowed` | 許可されていないメソッド |
| 409 | `conflict` | 汎用の状態競合 |
| 409 | `user_already_exists` | ユーザー登録済み（`users.firebase_uid` の UNIQUE 違反に限って変換する） |
| 409 | `item_not_editable` | 販売中（listed）以外の商品を編集・取り消そうとした |
| 409 | `item_not_purchasable` | 販売中でない（予約済み・売却済み）／同時購入で他の人が先に購入した |
| 409 | `price_changed` | `expected_price` と現在価格が異なる |
| 409 | `invalid_transaction_status` | 現在の取引状態ではその操作ができない |
| 409 | `upload_limit_exceeded` | 有効な未紐付け画像が上限（20 件）に達している |
| 413 | `payload_too_large` | 画像ファイルが 5 MiB 超、またはリクエスト全体が 6 MiB 超（受信中の実データ量で判定） |
| 413 | `image_dimensions_too_large` | 総画素数が 20,000,000 超 |
| 413 | `processed_image_too_large` | 再エンコード後のファイルが 5 MiB 超 |
| 415 | `unsupported_media_type` | JPEG / PNG / WebP 以外の形式 |
| 415 | `corrupted_image` | 画像としてデコードできない・破損している |
| 415 | `animated_image_not_supported` | アニメーション画像（MPO 形式の JPEG を除く） |
| 422 | `validation_error` | 入力検証エラー |
| 429 | `rate_limit_exceeded` | AI の利用上限（M1）。`Retry-After` は秒単位 |
| 500 | `internal_error` | 想定外のエラー（DB の実行中の接続障害を含む。§1.7） |
| 503 | `database_unavailable` | DB が未設定 |
| 503 | `ai_unavailable` | Gemini を利用できない |
| 503 | `auth_unavailable` | Firebase のトークン検証基盤を利用できない |
| 503 | `storage_unavailable` | GCS を利用できない（アップロード・署名付き URL の発行） |
| 503 | `service_unavailable` | 画像処理の同時実行枠の待機時間が上限を超えた |
| 503 | `ml_unavailable` | 【暫定】学習済みモデルを利用できない（M2） |

- 画像のエラーコード（`image_dimensions_too_large`・`processed_image_too_large`・`corrupted_image`・`animated_image_not_supported`）の名称と
  413 / 415 への割り当ては承認済み（R1-2）。
- 新しいコードは既存の `AppError` 系に `code=` を渡して作る（例: `ConflictError("…", code="item_not_purchasable")`）。
  413 / 415 のコードは、BE-03 のモジュール内で `AppError` のサブクラス（`status_code = 413` / `415`）を定義して送出する（共通基盤の変更不要）。

### 1.6 ページネーション

```json
{"items": [], "total": 0, "limit": 20, "offset": 0}
```

| パラメータ | 型 | 既定 | 制約 |
| --- | --- | --- | --- |
| `limit` | integer | 20 | 1〜100。範囲外は 422 |
| `offset` | integer | 0 | 0〜10000（A11）。範囲外は 422 |

- `total` はフィルター適用後の総件数。`offset >= total` のときは `items: []`。
- 並び順は必ず `id` を最後のキーに含めて安定させる。
- 例外: `GET /api/categories` はマスターデータのためページネーションせず `{"items": [...]}` のみ（A4）。

### 1.7 DB 障害時の応答

承認済み（R1-4）: 既存共通基盤の挙動を維持する。

- DB が未設定（Session Factory がない）: 既存の `get_db` が 503 `database_unavailable` を返す。
- **リクエストの処理中に発生した接続障害**（`OperationalError` など）: 初期実装では既存の `UnhandledExceptionMiddleware` により
  500 `internal_error` になる。業務 API ごとに例外を捕捉して 503 に変換することはしない（すべての例外を 503 にするのは誤分類の原因になるため）。
  503 への変換が必要になった場合は、共通基盤の変更として別途承認を得る。
- FE は 500 / 503 をどちらも「時間をおいて再試行」として扱う。**購入など更新系の API では自動再送しない**（§6.1）。

### 1.8 公開して良い情報
- ユーザーの公開情報は `id`・`display_name`・`created_at` のみ（`UserPublic`）。`firebase_uid`・メール等は全 API で返さない。
- 画像は `storage_key` ではなく、**サーバーが発行した短時間の署名付き URL**を返す（§2.1）。
- 取り消し済み（`withdrawn`）の商品は出品者以外には存在しないものとして扱う（404）。
- 取引は当事者（購入者・出品者）以外には存在しないものとして扱う（404）。

### 1.9 Location ヘッダー（A13）
取得可能なリソースの URL が存在する作成系 API だけに付与する。

| API | Location |
| --- | --- |
| U1 `POST /api/users` | `/api/me` |
| I3 `POST /api/items` | `/api/items/{item_id}` |
| T1 `POST /api/items/{item_id}/purchase` | `/api/transactions/{transaction_id}` |
| I7 `POST /api/images` | 付与しない（未紐付け画像を取得する API がないため） |

---

## 2. 共通スキーマ

詳細は openapi.yaml の `components.schemas`。**Pydantic のクラス名はコンポーネント名と一致させる**。

| スキーマ | フィールド |
| --- | --- |
| `UserPublic` | `id`, `display_name`, `created_at` |
| `UserMe` | `id`, `display_name`, `created_at`, `updated_at` |
| `Category` | `id`, `name`, `sort_order` |
| `ItemImage` | `id`, `url`（署名付き URL）, `sort_order` |
| `ItemSummary` | `id`, `name`, `price`, `condition`, `status`, `category_id`, `seller_id`, `thumbnail_url`（署名付き URL）, `created_at` |
| `ItemDetail` | `id`, `name`, `description`, `brand`, `condition`, `price`, `status`, `category`, `seller`(`UserPublic`), `images`(`ItemImage[]`、1〜5 件), `created_at`, `updated_at` |
| `ImageUpload` | `id`, `content_type`, `size_bytes`, `created_at`, `expires_at`（**URL を含まない**） |
| `Transaction` | `id`, `item`(`TransactionItem`), `buyer`, `seller`(`UserPublic`), `my_role`, `price`, `status`, `created_at`, `updated_at`, `shipped_at`, `completed_at`, `cancelled_at` |
| `TransactionItem` | `id`, `name`, `thumbnail_url`（署名付き URL、閲覧権限がなければ `null`） |
| `ItemSummaryPage` / `TransactionPage` | `items`, `total`, `limit`, `offset` |

### 2.1 画像 URL（署名付き URL）
- GCS のバケットは非公開。`ItemImage.url`・`ItemSummary.thumbnail_url`・`TransactionItem.thumbnail_url` は、
  **レスポンスを作るたびにサーバーが発行する V4 署名付き URL（GET のみ、有効期限 15 分）**。DB には保存しない。
- **発行時に公開範囲を確認する**: その商品をリクエストした人が閲覧できる場合だけ発行する。

  | 商品の状態 | 発行する相手 |
  | --- | --- |
  | `listed` / `reserved` / `sold` | 誰でも |
  | `withdrawn` | 出品者本人のみ（取引一覧のサムネイルで出品者以外が見る場合は `thumbnail_url: null`） |

- **制約**: 発行済みの URL は、商品の状態が変わっても（取り消し等）**有効期限（最長 15 分）までは利用できる**。
- サーバーは同じ画像の URL を最長 5 分間キャッシュして再利用してよい（署名処理の回数を減らすため）。そのため FE が受け取った URL の残り有効期間は**最短 10 分**。
  **署名付き URL をキャッシュから取得する場合も、リクエストごとに商品の現在の公開状態と閲覧権限を確認し、閲覧可能な場合のみ URL を返す。**（BE-03・BE-04・ML-02 で共通して遵守する）。キャッシュを導入するかどうかの最終判断は INFRA-01 の計測結果に委ねる。
- **期限切れ時の再取得（FE）**: 画像 URL を恒久的な識別子として保存しない。API のレスポンスのキャッシュは 10 分以内にし、
  `<img>` の読み込みに失敗した場合（期限切れは GCS が 400/403 を返す）は、**元のリソース（商品詳細・一覧・取引）を 1 回だけ再取得**して新しい URL に差し替える。
  それでも失敗する場合は代替画像を表示する。
- URL の署名に失敗した場合は 503 `storage_unavailable`。

### 2.2 Enum の表示ラベル（FE 用の参考）

| condition | 表示 | status（商品） | 表示 | status（取引） | 表示 |
| --- | --- | --- | --- | --- | --- |
| `new` | 新品・未使用 | `listed` | 販売中 | `purchased` | 発送待ち |
| `like_new` | 未使用に近い | `reserved` | 取引中 | `shipped` | 受取待ち |
| `good` | 目立った傷や汚れなし | `sold` | 売り切れ | `completed` | 取引完了 |
| `fair` | やや傷や汚れあり | `withdrawn` | 出品取り消し | `cancelled` | キャンセル |
| `poor` | 傷や汚れあり | | | | |
| `very_poor` | 全体的に状態が悪い | | | | |

---

## 3. エンドポイント一覧

認証の列は §1.2 の 4 種類（不要・任意・必須・登録）。

| ID | メソッド | パス | 認証 | 権限 | 担当 | 区分 |
| --- | --- | --- | --- | --- | --- | --- |
| U1 | POST | `/api/users` | 登録 | 有効なトークンを持つ未登録ユーザー | BE-02 | 確定 |
| U2 | GET | `/api/me` | 必須 | 本人 | BE-02 | 確定 |
| U3 | PATCH | `/api/me` | 必須 | 本人 | BE-02 | 確定 |
| U4 | GET | `/api/users/{user_id}` | 不要 | 誰でも | BE-02 | 確定 |
| U5 | GET | `/api/users/{user_id}/items` | 任意 | 誰でも（withdrawn は本人のみ） | BE-03 | 確定 |
| I1 | GET | `/api/items` | 不要 | 誰でも | BE-03 | 確定 |
| I2 | GET | `/api/items/{item_id}` | 任意 | 誰でも（withdrawn は出品者のみ） | BE-03 | 確定 |
| I3 | POST | `/api/items` | 必須 | 登録ユーザー | BE-03 | 確定 |
| I4 | PATCH | `/api/items/{item_id}` | 必須 | 出品者 | BE-03 | 確定 |
| I5 | DELETE | `/api/items/{item_id}` | 必須 | 出品者 | BE-03 | 確定 |
| I6 | GET | `/api/categories` | 不要 | 誰でも | BE-03 | 確定 |
| I7 | POST | `/api/images` | 必須 | 登録ユーザー | BE-03 | 確定 |
| T1 | POST | `/api/items/{item_id}/purchase` | 必須 | 出品者以外 | BE-04 | 確定 |
| T2 | GET | `/api/transactions` | 必須 | 当事者の取引のみ | BE-04 | 確定 |
| T3 | GET | `/api/transactions/{transaction_id}` | 必須 | 当事者 | BE-04 | 確定 |
| T4 | POST | `/api/transactions/{transaction_id}/ship` | 必須 | 出品者 | BE-04 | 確定 |
| T5 | POST | `/api/transactions/{transaction_id}/complete` | 必須 | 購入者 | BE-04 | 確定 |
| T6 | POST | `/api/transactions/{transaction_id}/cancel` | 必須 | 当事者 | BE-04 | 確定 |
| M1 | POST | `/api/ai/description` | 必須 | 登録ユーザー | AI-01 | 確定 |
| M2 | POST | `/api/ai/price-prediction` | 必須 | 登録ユーザー | ML-01 | 暫定 |
| M3 | GET | `/api/items/{item_id}/similar` | 不要 | 誰でも | ML-02 | 暫定 |

- パスパラメータ名は `user_id` / `item_id` / `transaction_id`（A3）。UUID 形式でなければ 422（`uuid_parsing`）。
- M1〜M3 はパス・メソッド・認証は確定、詳細な入出力が暫定（§7）。
- 全業務 API で起こり得るエラー: 500 `internal_error`、503（`database_unavailable` など）。
  認証が任意・必須・登録の API は §1.2 の 401 / 403 / 503 も起こり得る（OpenAPI の各操作に記載）。以下では業務固有のエラーを記載する。
- 以下の JSON 例は**省略のない完全な JSON**で、`<!-- schema: … -->` を付けた例は検証スクリプトでスキーマと照合している。

---

## 4. ユーザー API（BE-02）

### U1. POST /api/users — ユーザー登録
- 認証: 登録（有効なトークンを持つ未登録ユーザー）。`firebase_uid` は検証済みトークンの `uid`。
- リクエスト `UserCreate`: `display_name`（必須、前後空白除去後 1〜50 文字）
- レスポンス: **201** `UserMe`、`Location: /api/me`
- エラー: 409 `user_already_exists`（登録済み。同時登録でも DB の UNIQUE 制約で重複を防ぎ、違反を 409 に変換する）、422
- DB: `users` に INSERT
- FE のフロー: ログイン → `GET /api/me` → 403 `user_not_registered` なら登録画面 → `POST /api/users`。
  **409 を受け取った場合は `GET /api/me` で登録状態を確認**し、登録済みならそのまま利用を続ける（別タブでの登録・再送など）。

リクエスト:
<!-- schema: UserCreate -->
```json
{"display_name": "たろう"}
```
レスポンス（201）:
<!-- schema: UserMe -->
```json
{"id": "8d0e7a52-1f7c-4a0b-9f45-2b1c3d4e5f60", "display_name": "たろう", "created_at": "2026-12-12T03:15:00Z", "updated_at": "2026-12-12T03:15:00Z"}
```

### U2. GET /api/me — 自分の情報
- レスポンス: **200** `UserMe`
- DB: `users`（`firebase_uid` で検索）

### U3. PATCH /api/me — 自分の情報の更新
- リクエスト `UserUpdate`: `display_name`（任意、1〜50 文字。指定時は `null` 不可）。`{}` は何も変更せず 200。
- レスポンス: **200** `UserMe`
- エラー: 422

### U4. GET /api/users/{user_id} — 公開プロフィール
- レスポンス: **200** `UserPublic`
- エラー: 404、422

<!-- schema: UserPublic -->
```json
{"id": "8d0e7a52-1f7c-4a0b-9f45-2b1c3d4e5f60", "display_name": "たろう", "created_at": "2026-12-12T03:15:00Z"}
```

### U5. GET /api/users/{user_id}/items — ユーザーの出品一覧
- 認証: 任意。
- クエリ: `status`（任意: `listed` / `reserved` / `sold` / `withdrawn`）、`limit`、`offset`
  - 省略時: `listed`・`reserved`・`sold`（`withdrawn` を除く）。本人でも同じ。
  - `status=withdrawn` は本人のみ。本人以外（匿名を含む）は 403 `forbidden`（A9）。
- 並び順: `created_at` 降順, `id` 降順
- レスポンス: **200** `ItemSummaryPage`
- エラー: 404（ユーザーが存在しない）、403、422
- DB: `items`, `item_images`

---

## 5. 商品 API（BE-03）

### I1. GET /api/items — 商品検索・一覧
- 認証: 不要。**`status = 'listed'` の商品だけを返す**（A5）。
- クエリ:

  | パラメータ | 型 | 検証・意味 |
  | --- | --- | --- |
  | `q` | string | 1〜100 文字。空白区切りの各語（最大 5 語）が `name`・`description`・`brand` のいずれかに部分一致（大文字小文字無視、AND）。`%`・`_`・`\` はエスケープ |
  | `category_id` | uuid | 一致。存在しない ID は空の結果 |
  | `condition` | enum | `ItemCondition` のいずれか |
  | `min_price` / `max_price` | integer | 1〜9999999。`min_price > max_price` は 422 |
  | `sort` | enum | `newest`（既定）/ `price_asc` / `price_desc`。いずれも最後に `created_at` 降順・`id` 降順 |
  | `limit` / `offset` | integer | §1.6 |

- レスポンス: **200** `ItemSummaryPage`
- エラー: 422
- DB: `items`, `item_images`

レスポンス（200）:
<!-- schema: ItemSummaryPage -->
```json
{"items": [{"id": "5b1e2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "name": "白スニーカー 26cm", "price": 3200, "condition": "good", "status": "listed", "category_id": "0b6f7c2e-1a2b-4c3d-8e4f-5a6b7c8d9e01", "seller_id": "8d0e7a52-1f7c-4a0b-9f45-2b1c3d4e5f60", "thumbnail_url": "https://storage.googleapis.com/your-image-bucket/images/7a9c1d2e-3f4a-4b5c-8d6e-7f8a9b0c1d2e.jpg?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Expires=900&X-Goog-Signature=abc123", "created_at": "2026-12-12T03:20:00Z"}], "total": 1, "limit": 20, "offset": 0}
```

### I2. GET /api/items/{item_id} — 商品詳細
- 認証: 任意。`listed` / `reserved` / `sold` は誰でも閲覧可。`withdrawn` は出品者本人のみ（それ以外は 404）。
- レスポンス: **200** `ItemDetail`（`images` は `sort_order` 昇順、1〜5 件）
- エラー: 404、422
- DB: `items`, `categories`, `users`, `item_images`

### I3. POST /api/items — 出品
- リクエスト `ItemCreate`:

  | フィールド | 型 | 必須 | 検証 |
  | --- | --- | --- | --- |
  | `name` | string | ✓ | 1〜100 文字 |
  | `description` | string | ✓ | 1〜2000 文字 |
  | `brand` | string \| null | | 0〜100 文字。空文字は `null` に正規化 |
  | `condition` | enum | ✓ | `ItemCondition` |
  | `price` | integer | ✓ | 1〜9999999 |
  | `category_id` | uuid | ✓ | 存在すること（なければ 400 `invalid_category`） |
  | `image_ids` | uuid[] | ✓ | 1〜5 件（A7）・重複不可。本人がアップロードした有効な未紐付け画像の `id`。配列の順が表示順 |

- 処理: `seller_id` は現在のユーザー、`status` は `listed` 固定。画像の紐付けは [database-schema.md §8.1](database-schema.md#81-商品登録post-apiitems)。
- レスポンス: **201** `ItemDetail`、`Location: /api/items/{item_id}`
- エラー: 400 `invalid_image` / `invalid_category`、422（件数・重複・形式）
- DB: `items`・`item_images` に INSERT、`image_uploads` を DELETE（1 トランザクション）

リクエスト:
<!-- schema: ItemCreate -->
```json
{"name": "白スニーカー 26cm", "description": "数回着用しました。箱なし。", "brand": null, "condition": "good", "price": 3200, "category_id": "0b6f7c2e-1a2b-4c3d-8e4f-5a6b7c8d9e01", "image_ids": ["1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f", "9e8f7a6b-5c4d-4e3f-8a2b-1c0d9e8f7a6b"]}
```

### I4. PATCH /api/items/{item_id} — 商品の編集
- 権限: 出品者のみ。`status = 'listed'` のときだけ編集可。
- リクエスト `ItemUpdate`: `name` / `description` / `brand` / `condition` / `price` / `category_id` / `image_ids`（すべて任意。検証は I3 と同じ。`brand` のみ `null` で削除可）
  - `image_ids` を指定すると画像を全体で置き換える（1〜5 件）。要素は「**この商品の**既存の `ItemImage.id`」または「本人の有効な未紐付けの `ImageUpload.id`」。
    外れた既存画像は削除する（[database-schema.md §8.2](database-schema.md#82-商品の画像差し替えpatch-apiitemsitem_id-の-image_ids)）。
  - `status` は変更不可（未知のフィールドとして 422）。
- レスポンス: **200** `ItemDetail`
- エラー: 403 `forbidden`（出品者以外）、404（存在しない、または他人の withdrawn）、409 `item_not_editable`、400 `invalid_image` / `invalid_category`、422

### I5. DELETE /api/items/{item_id} — 出品の取り消し
- 権限: 出品者のみ。物理削除せず `status` を `withdrawn` にする（A6）。
- `listed` → `withdrawn`: **204**。既に `withdrawn`: **204**（冪等）。
- エラー: 403、404、409 `item_not_editable`（`reserved` / `sold`）
- 画像は削除しない。

### I6. GET /api/categories — カテゴリ一覧
- 認証: 不要。`sort_order` 昇順、同値は `name` 昇順。
- レスポンス: **200** `CategoryList`（`{"items": [...]}`、ページネーションなし）

<!-- schema: CategoryList -->
```json
{"items": [{"id": "2f3a4b5c-6d7e-4f80-9a1b-2c3d4e5f6a7b", "name": "レディース", "sort_order": 10}, {"id": "0b6f7c2e-1a2b-4c3d-8e4f-5a6b7c8d9e01", "name": "メンズ", "sort_order": 20}]}
```

### I7. POST /api/images — 画像アップロード
- リクエスト: `multipart/form-data`、フィールド `file`（1 リクエスト 1 枚）。
- **プレビュー**: 出品前の画像プレビューは FE のローカルファイル（`URL.createObjectURL`）を使う。レスポンスに画像の URL は含めない。
- 検証と加工（S1・A10）:

  | # | 処理 | 条件 | 失敗時 |
  | --- | --- | --- | --- |
  | 1 | リクエスト全体のサイズ | 6 MiB（6,291,456 バイト、境界文字・ヘッダー分の余裕を含む）以下。`Content-Length` があれば本文を読む前に確認し、さらに**受信中の実データ量**でも制限する（下記） | 413 `payload_too_large` |
  | 2 | ファイル本体のサイズ | 1〜5,242,880 バイト。上限＋1 バイトまでしか読まない | 413 `payload_too_large` |
  | 3 | 形式 | **クライアントの `Content-Type`・拡張子は信用しない**。Pillow で開いて判定した形式が JPEG / PNG / WebP | 415 `unsupported_media_type` |
  | 4 | 総画素数 | 幅×高さ ≤ 20,000,000。**デコード（`load()`）の前に**ヘッダーの寸法で確認する | 413 `image_dimensions_too_large` |
  | 5 | アニメーション | MPO 形式の JPEG を除き、`getattr(img, "is_animated", False)` または `n_frames > 1` なら拒否 | 415 `animated_image_not_supported` |
  | 6 | デコード | Pillow で実際に全体をデコードできる（`Image.MAX_IMAGE_PIXELS = 20_000_000`、`DecompressionBombWarning` はエラーとして扱う） | 415 `corrupted_image` |
  | 7 | 向き | `ImageOps.exif_transpose()` で EXIF Orientation を反映 | — |
  | 8 | 再エンコード | 入力と同じ形式で保存し直す（JPEG: 品質 85、PNG: 最適化、WebP: 品質 85）。**EXIF・位置情報・XMP・ICC 等のメタデータを引き継がない** | — |
  | 9 | 保存後のサイズ | 再エンコード後 1〜5,242,880 バイト | 413 `processed_image_too_large` |
  | 10 | 件数 | 本人の有効な未紐付け画像が 20 件未満（同時アップロードでも超えない: [database-schema.md §9.2](database-schema.md#92-アップロードpost-apiimages)） | 409 `upload_limit_exceeded` |

- MPO 形式の JPEG はアニメーションと区別し、主画像（先頭）に通常の画像検証・向き補正・再エンコードを適用して JPEG として保存する。入力サイズの制限はファイル全体に適用する。
- 保存されるのは**サーバーが再エンコードしたデータだけ**。`size_bytes`・`content_type` は保存後のデータの値。
- GCS のキーはサーバーが生成（`images/{uuid4}.{jpg|png|webp}`）。元のファイル名は保存しない。有効期限は 24 時間。
- レスポンス: **201** `ImageUpload`（Location ヘッダーなし）
- エラー: 413、415、409、422（`file` がない）、503 `storage_unavailable`、503 `service_unavailable`（画像処理の同時実行枠の待機時間超過）
- DB: `image_uploads` に INSERT（GCS → DB の順。失敗時の扱いは [database-schema.md §9](database-schema.md#9-未紐付け画像db-と-gcs-の整合性確定)）
- **リクエスト全体の上限は、`Content-Length` がない場合や実際の本文と一致しない場合でも、受信中の実データ量に基づいて制限する。**
  `Content-Length` は信用せず、本文を受信しながら累計バイト数を数え、6 MiB を超えた時点で受信を打ち切って 413 `payload_too_large` を返す。
  この制限は `UploadFile` がハンドラーに渡る前の受信処理（Starlette の multipart 解析による一時ファイルへの書き込み）より前に効かせる必要がある。
- Cloud Run のリクエスト上限（32 MiB）は**6 MiB の上限の保証として扱わない**（あくまで基盤側の上限）。
- 実装方法（受信を数える仕組みと配置場所）は BE-03 が決定し、`Content-Length` なし・過少申告のリクエストで 413 になることをテストで確認する。
  共通基盤（`main.py`・`middleware.py`）の変更が必要になる場合は、事前に承認を得る。

レスポンス（201）:
<!-- schema: ImageUpload -->
```json
{"id": "1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f", "content_type": "image/jpeg", "size_bytes": 482133, "created_at": "2026-12-12T03:18:00Z", "expires_at": "2026-12-13T03:18:00Z"}
```

---

## 6. 取引 API（BE-04）

### 共通
- `Transaction.my_role` は閲覧者の役割（`buyer` / `seller`）。
- 当事者以外は 404 `not_found`（取引の存在を隠す）。当事者だが役割が違う操作は 403 `forbidden`。
- 状態遷移・排他制御・更新件数の確認は [database-schema.md §7](database-schema.md#7-同時実行制御状態遷移確定)。

### T1. POST /api/items/{item_id}/purchase — 購入（擬似決済）
- 権限: 出品者以外の登録ユーザー。`status = 'listed'` の商品のみ。
- リクエスト `PurchaseRequest`（ボディ省略可）:

  | フィールド | 型 | 必須 | 意味 |
  | --- | --- | --- | --- |
  | `expected_price` | integer | API 上は任意 | 購入確認画面で表示した価格（1〜9999999）。**FE-05 は必ず送信する**。現在価格と異なれば 409 `price_changed`（購入しない） |

- **価格照合は購入処理と同一トランザクション内で行う**（商品の条件付き UPDATE の `RETURNING price` と比較し、不一致なら例外で rollback）。
- **取引の価格はサーバーが `items.price` から確定する**。`expected_price` は照合だけに使い、購入価格として採用しない。
- 処理: 商品 `listed → reserved`、取引 `purchased` を作成。実際の決済は行わない。
- レスポンス: **201** `Transaction`、`Location: /api/transactions/{transaction_id}`
- エラー（判定順）:
  1. 404 `not_found`: 商品が存在しない、または `withdrawn`
  2. 403 `cannot_purchase_own_item`: 出品者本人
  3. 409 `item_not_purchasable`: `reserved` / `sold`、または同時購入で他の人が先に購入した
  4. 409 `price_changed`: `expected_price` 不一致
- DB: `items` を UPDATE、`transactions` に INSERT

リクエスト:
<!-- schema: PurchaseRequest -->
```json
{"expected_price": 3200}
```

### 6.1 購入の通信障害時の復旧フロー（FE-05 の実装条件）

購入リクエストを送った後に通信障害・タイムアウト・5xx で**結果が分からない**場合、購入失敗と断定しない。

```mermaid
flowchart TD
    A[購入ボタン押下<br/>ボタンを無効化して T1 を送信<br/>expected_price を必ず付与] --> B{応答}
    B -->|201| OK[取引画面へ遷移]
    B -->|409 price_changed| P[商品を再取得し最新価格を表示<br/>利用者が再確認したら新しい expected_price で再送]
    B -->|409 item_not_purchasable<br/>通信障害・タイムアウト・5xx| W[「購入状況を確認中」と表示<br/>自動再購入はしない]
    W --> C[T2 を item_id=対象商品・role=buyer で取得]
    C --> D{status が cancelled 以外の<br/>自分の取引がある}
    D -->|ある| OK2[既存の取引画面へ遷移]
    D -->|ない| E[I2 で商品を再取得]
    E -->|reserved / sold| C2[T2 を再取得して自分の取引を再確認]
    C2 -->|cancelled 以外の自分の取引がある| OK2
    C2 -->|ない| G[他の人が購入済みと表示]
    E -->|listed| L[最初の購入処理が未完了の可能性があるため<br/>購入は未確定と表示し、最新価格を表示<br/>「購入状況を再確認」と「この価格で購入する」を提示]
    E -->|404| H[出品が取り消されたと表示]
    C -->|取得に失敗| R[「購入状況を確認中」のまま<br/>「購入状況を再確認」ボタンを表示]
    E -->|取得に失敗| R
    L -->|購入状況を再確認| C
    R -->|購入状況を再確認| C
    L -->|この価格で購入する（利用者の明示操作）| A
```

FE-05 は次の条件を満たして実装する。

1. **自動再購入を行わない。** 購入 API（T1）の再送は、利用者が最新価格を確認して「この価格で購入する」を明示的に操作した場合だけ。
2. 結果を確定できない間は**「購入状況を確認中」**と表示し、失敗とは表示しない。
3. 自分の購入の確認には **`GET /api/transactions?item_id={item_id}&role=buyer`** を使い、**`status` が `cancelled` の取引は購入成功の判定から除外**する
   （キャンセル後の再販売で、過去のキャンセル済み取引が残っているため）。商品単位で絞り込むので、ページネーションされた履歴の先頭だけで判定する誤りは起きない。
4. 商品が **`reserved` / `sold` の場合も、自分の取引一覧を再確認**してから「他の人が購入済み」と判断する（最初の確認の直後に自分の購入が確定した可能性があるため）。
5. 商品が **`listed` でも、最初の購入処理がまだ完了していない可能性**を考慮し、購入不成立と断定しない（購入は未確定と表示する）。
6. 利用者が明示的に実行できる**「購入状況を再確認」操作**（T2・I2 の再取得のみで、購入はしない）を提供する。
7. 自分の購入成立（`cancelled` 以外の自分の取引）を確認できた場合は、**既存の取引画面へ遷移**する。

- 利用者が再送しても、商品の条件付き UPDATE と部分一意インデックスにより二重購入にはならない
  （最初の購入が成立していれば 409 `item_not_purchasable` → 上のフローで自分の取引が見つかる）。

### T2. GET /api/transactions — 自分の取引一覧
- クエリ:

  | パラメータ | 型 | 意味 |
  | --- | --- | --- |
  | `role` | `buyer` / `seller` / `all` | 自分が購入者／出品者／両方（既定 `all`） |
  | `status` | `TransactionStatus` | 任意 |
  | `item_id` | uuid | 任意。その商品の取引だけに絞る |
  | `limit` / `offset` | integer | §1.6 |

- **常に自分が当事者の取引だけが対象**（`buyer_id = 自分 OR items.seller_id = 自分`）。`role`・`status`・`item_id` はこの範囲をさらに絞り込む（AND）。
- `item_id` の商品が存在しない・自分が当事者の取引がない場合は **200 で `items: []`, `total: 0`**（エラーにせず、存在を推測させない）。
- 並び順: `created_at` 降順, `id` 降順
- レスポンス: **200** `TransactionPage`
- エラー: 422
- DB: `transactions` JOIN `items`、`users`、`item_images`

### T3. GET /api/transactions/{transaction_id} — 取引詳細
- レスポンス: **200** `Transaction`
- エラー: 404（存在しない・当事者以外）、422

### T4. POST /api/transactions/{transaction_id}/ship — 発送通知
- 権限: 出品者。`purchased → shipped`、`shipped_at` を記録。商品は `reserved` のまま。リクエストボディなし。
- レスポンス: **200** `Transaction`
- エラー: 404、403（購入者）、409 `invalid_transaction_status`

### T5. POST /api/transactions/{transaction_id}/complete — 受取確認・取引完了
- 権限: 購入者。`shipped → completed`、`completed_at` を記録。商品 `reserved → sold`。
- レスポンス: **200** `Transaction`
- エラー: 404、403（出品者）、409 `invalid_transaction_status`

### T6. POST /api/transactions/{transaction_id}/cancel — キャンセル
- 権限: 購入者・出品者。**発送前（`purchased`）のみ**。`→ cancelled`、`cancelled_at` を記録。商品 `reserved → listed`（再販売可能）。
- レスポンス: **200** `Transaction`
- エラー: 404、409 `invalid_transaction_status`（`shipped` / `completed` / `cancelled`。古い取引 ID での操作を含む）

T4 のレスポンス（200）:
<!-- schema: Transaction -->
```json
{"id": "c4f1a2b3-c4d5-4e6f-8a7b-9c0d1e2f3a4b", "item": {"id": "5b1e2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "name": "白スニーカー 26cm", "thumbnail_url": "https://storage.googleapis.com/your-image-bucket/images/7a9c1d2e-3f4a-4b5c-8d6e-7f8a9b0c1d2e.jpg?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Expires=900&X-Goog-Signature=abc123"}, "buyer": {"id": "2a3b4c5d-6e7f-4a8b-9c0d-1e2f3a4b5c6d", "display_name": "はなこ", "created_at": "2026-12-10T01:00:00Z"}, "seller": {"id": "8d0e7a52-1f7c-4a0b-9f45-2b1c3d4e5f60", "display_name": "たろう", "created_at": "2026-12-12T03:15:00Z"}, "my_role": "seller", "price": 3200, "status": "shipped", "created_at": "2026-12-12T04:00:00Z", "updated_at": "2026-12-12T05:00:00Z", "shipped_at": "2026-12-12T05:00:00Z", "completed_at": null, "cancelled_at": null}
```

409 の例:
<!-- schema: CommonErrorResponse -->
```json
{"error": {"code": "price_changed", "message": "商品の価格が変更されました。最新の価格を確認してください", "details": null}}
```

---

## 7. AI・ML API

| API | 確定している部分 | 暫定の部分（ML-00 / ML-01 / ML-02 の結果で変更し得る） |
| --- | --- | --- |
| M1 | 登録済みユーザーのテキスト入力、説明文の生成、利用上限とエラー | なし |
| M2 | パス・メソッド・認証必須・`predicted_price`（整数円、1〜9999999）を返す | 入力項目、`min_price` / `max_price` の有無、503 `ml_unavailable` の条件 |
| M3 | パス・メソッド・認証不要・`ItemSummaryPage` を返す・`listed` のみ・自身を除く | 類似度の算出方法、モデルがない場合のフォールバック |

暫定部分を変更する場合は、担当タスクが本書と openapi.yaml を更新して報告する。

### M1. POST /api/ai/description — 商品説明文の生成（AI-01）
- 登録済みユーザーの認証が必須。テキスト入力のみで、画像は受け付けない。
- `AiDescriptionRequest` は `name`（必須 1〜100 文字）、`category_id`（任意）、`brand`（任意 ≤100 文字）、`condition`（任意）、`notes`（任意 ≤500 文字）。
- **200** `AiDescriptionResponse` は `{"description": "…"}`。日本語で 300〜500 文字程度を目安に生成し、最大 2000 文字に切り詰める。入力はシステム指示と区別し、未入力の商品情報を捏造しないよう指示する。生成結果は保存せず、出品前にユーザーが確認・編集する。
- Gemini の最大出力は既定 2048 トークン（`AI_DESCRIPTION_MAX_OUTPUT_TOKENS`）、タイムアウトは既定 30 秒（`GEMINI_TIMEOUT_SECONDS`）。自動リトライなし。
- エラーは 400 `invalid_category`、401、403、422、429 `rate_limit_exceeded`、503 `ai_unavailable`（Gemini 障害・タイムアウト等）。認証関連は共通仕様に従う。

| 対象 | 既定の上限 | 変更用の環境変数 |
| --- | --- | --- |
| ユーザーごと | 直近 60 秒間に 5 回 | `AI_RATE_LIMIT_USER_PER_MINUTE` |
| ユーザーごと | UTC 日次 50 回 | `AI_RATE_LIMIT_USER_PER_DAY` |
| サービス全体 | UTC 日次 500 回 | `AI_RATE_LIMIT_GLOBAL_PER_DAY` |

日次枠は UTC 0 時に更新する。いずれかの上限に達すると 429 を返し、該当する全制限の解除待ち時間の最大値を秒単位で切り上げて `Retry-After` に設定する（最小 1 秒）。
認証・入力・カテゴリ検証エラーと上限超過では枠を消費しない。Gemini 呼び出し前に確保した枠は生成失敗時も原則返却しない。

### M2. POST /api/ai/price-prediction — 出品価格の予測（ML-01）
- 認証: 必須。
- リクエスト `PricePredictionRequest`【暫定】: `name`（必須）、`description`、`category_id`（必須）、`brand`、`condition`（必須）
- レスポンス `PricePredictionResponse`【暫定】: `predicted_price`（1〜9999999）、`min_price`、`max_price`（null 可）
- エラー: 400 `invalid_category`、422、503 `ml_unavailable`
- モデルは起動時または初回利用時に 1 度だけ読み込む。リクエストごとに学習しない。

### M3. GET /api/items/{item_id}/similar — 類似商品（ML-02）
- 認証: 不要。クエリ `limit` / `offset`（§1.6）。
- レスポンス: **200** `ItemSummaryPage`（類似度の高い順。`listed` のみ、対象商品自身を除く）
- 対象商品が存在しない・`withdrawn` → 404。
- 【暫定】学習済みモデルを利用できない場合は 503 にせず、同じカテゴリの新着商品を返す。

---

## 8. 異常系の挙動（横断）

| ケース | 挙動 |
| --- | --- |
| 同時に 2 人が購入 | 1 人は 201、もう 1 人は 409 `item_not_purchasable` |
| 購入ボタンの二度押し | 2 回目は 409 `item_not_purchasable`（有効な取引は 1 件） |
| 出品者の値上げと購入が同時 | 商品の行ロックで直列化。`expected_price` が旧価格なら 409 `price_changed`（旧価格での誤購入は起きない） |
| 取り消しと購入が同時 | 一方だけ成功（取り消し後の購入は 404、購入後の取り消しは 409） |
| 発送とキャンセルが同時 | 先に commit した方だけ成功。もう一方は 409 `invalid_transaction_status`（商品は更新されない） |
| 購入の応答が通信障害で不明 | FE は自動再送せず §6.1 の手順で確認 |
| 同じ画像 ID を 2 つの商品で同時に使用 | 一方は成功、もう一方は 400 `invalid_image` |
| 同じユーザーの同時アップロード | 20 件を超える分は 409 `upload_limit_exceeded`（アップロード済みの GCS オブジェクトは削除） |
| 画像アップロード後の DB 処理失敗 | commit 前の失敗は GCS を即時削除、commit の成否不明は保持して後で回収 |
| Gemini のタイムアウト・障害 | 503 `ai_unavailable`（固定文言） |
| トークン期限切れ | 401 `unauthorized` + `WWW-Authenticate: Bearer realm="api", error="invalid_token"` |
| 処理中の DB 接続障害 | 500 `internal_error`（§1.7） |

---

## 9. 承認記録

| # | 事項 | 状態・条件 |
| --- | --- | --- |
| A1 | 追加エラーコード（§1.5） | 承認済み |
| A2 | 未登録は 403 `user_not_registered`、重複登録は 409 | 承認済み。FE は 409 のとき `GET /api/me` で確認。同時登録は UNIQUE 制約で防ぐ |
| A3 | パスパラメータ名 `user_id` / `item_id` / `transaction_id` | 承認済み |
| A4 | `GET /api/categories` はページネーションせず `{"items": [...]}` | 承認済み |
| A5 | `GET /api/items` は `listed` のみ | 承認済み |
| A6 | 取り消しは `withdrawn`・冪等 204・再出品なし | 承認済み |
| A7 | 商品画像 1〜5 枚必須（作成・更新・デモデータ） | 承認済み |
| A8 | 購入の `expected_price` | 承認済み（条件付き）: API 上は任意、FE は必ず送信、同一トランザクションで照合、不一致は 409 `price_changed`、購入価格はサーバーで確定 |
| A9 | `GET /api/users/{id}/items` の `status` フィルター・withdrawn は本人のみ | 承認済み |
| A10 | 画像仕様 | 承認済み（条件付き）: 非公開 GCS・署名付き URL・Pillow 再エンコード・2,000 万画素・アニメーション拒否・20 件・24 時間（§2.1・I7） |
| A11 | `offset` の上限 10000、価格の上限 9999999 | 承認済み |
| A12 | 未知のフィールドを 422 で拒否 | 承認済み |
| A13 | Location ヘッダー | 承認済み（条件付き）: 取得可能なリソース URL がある場合のみ（§1.9） |
| S1 | Pillow による再エンコードと EXIF 除去 | 承認済み |
| R1-2 | 画像エラーの HTTP 413・415 と各エラーコード（§1.5） | 承認済み |
| R1-3 | multipart 全体 6 MiB・入力画像 5 MiB・保存後画像 5 MiB、実際の受信データ量に基づく制限（I7） | 承認済み |
| R1-4 | 実行中の DB 接続障害は 500（既存共通基盤の挙動を維持）（§1.7） | 承認済み |
