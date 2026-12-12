# DB スキーマ設計（ARCH-01 / ARCH-01-R1）

> 対象: PostgreSQL 16 / SQLAlchemy 2.x / Alembic
> 関連: [architecture.md](architecture.md)・[api-contract.md](api-contract.md)・[openapi.yaml](openapi.yaml)
>
> 本書の DDL は**設計を示すための参考**です。実際のテーブルは DB-01 が `app/models/` と
> Alembic の初期マイグレーションで作成します（本タスクではモデル・revision を作成しません）。

## 0. 凡例

| 表記 | 意味 |
| --- | --- |
| **【確定】** | ARCH-01 の依頼で確定済み、または全体管理側が承認済み（D1〜D10・A1〜A13・S1・ARCH-01-R1 の確定仕様） |
| **【暫定】** | AI・ML の結果に依存し、後で変わり得る仕様（本書では該当なし） |
| **【要判断】** | ARCH-01-R1 で新たに見つかった、全体管理側の判断が必要な事項（§12） |

---

## 1. 全体方針【確定】

| 項目 | 方針 |
| --- | --- |
| 主キー | `UUID`（SQLAlchemy `Uuid` 型、アプリ側で `uuid.uuid4()` を既定値にする） |
| 日時 | `TIMESTAMPTZ`（UTC で保存）。`created_at` / `updated_at` は `server_default=now()` |
| 金額 | `INTEGER`（日本円の整数）。**商品価格・取引価格・購入時の照合価格はすべて 1〜9,999,999**（D4） |
| 文字列長 | `VARCHAR(n)`（PostgreSQL の `n` は文字数）（D3） |
| 空白の扱い | **API 側の正規化が主**（前後の空白を `str.strip()` で除去し、空なら 422）。DB の CHECK は `btrim()` による半角スペースのみの値の拒否に限る（タブ・全角スペース等は API で保証） |
| Enum | ネイティブ ENUM 型を使わず `VARCHAR(20)` + CHECK 制約（D2、§3） |
| 削除 | 業務データは物理削除しない。商品は `withdrawn`、取引は `cancelled` で終了させる（D7） |
| 外部キー | 原則 `ON DELETE RESTRICT`。画像（`item_images`・`image_uploads`）のみ `CASCADE`（D7、§4） |
| 制約名 | `app.db.NAMING_CONVENTION` に従う。複合インデックス・部分インデックスは名前を明示する（§1.1） |
| スキーマ変更 | Alembic のみ。`create_all()` は使わない |

### 1.1 制約名の指定（DB-01 の注意点）
既存の命名規則は `"ck": "ck_%(table_name)s_%(constraint_name)s"` なので、ORM の `CheckConstraint` には
**短い名前**（例: `name="price_range"`）を指定する。`name="ck_items_price_range"` と書くと接頭辞が二重になる。
本書の DDL に書いた制約名は**生成後の名前**であり、DB-01 は生成された名前が本書と一致することを確認する。

### 1.2 `updated_at` の更新
- ORM 経由の更新は `onupdate=func.now()` で自動更新する。
- `update(Item).where(...)` などの Core の UPDATE 文では `onupdate` が働かない場合があるため、
  条件付き UPDATE（§7）では `updated_at=func.now()` を必ず明示する。

### 1.3 タイムゾーン
- psycopg はセッションのタイムゾーンで値を返すため、レスポンス用スキーマで UTC に変換して `Z` 付きの ISO 8601 で出力する
  （`app/schemas/common.py` の `UtcDatetime`。[architecture.md §4.2](architecture.md#42-共通スキーマdb-01-が提供)）。

---

## 2. ER 図

```mermaid
erDiagram
    users ||--o{ items : "seller_id"
    users ||--o{ transactions : "buyer_id"
    users ||--o{ image_uploads : "uploader_id"
    categories ||--o{ items : "category_id"
    items ||--|{ item_images : "item_id（1〜5 枚）"
    items ||--o{ transactions : "item_id（キャンセル以外は最大 1 件）"

    users {
        uuid id PK
        varchar firebase_uid UK
        varchar display_name
        timestamptz created_at
        timestamptz updated_at
    }
    categories {
        uuid id PK
        varchar name UK
        int sort_order
    }
    items {
        uuid id PK
        uuid seller_id FK
        uuid category_id FK
        varchar name
        varchar description
        varchar brand "NULL 可"
        varchar condition
        int price
        varchar status
        timestamptz created_at
        timestamptz updated_at
    }
    item_images {
        uuid id PK
        uuid item_id FK
        varchar storage_key UK
        smallint sort_order
        timestamptz created_at
    }
    transactions {
        uuid id PK
        uuid item_id FK
        uuid buyer_id FK
        int price
        varchar status
        timestamptz created_at
        timestamptz updated_at
        timestamptz shipped_at "NULL 可"
        timestamptz completed_at "NULL 可"
        timestamptz cancelled_at "NULL 可"
    }
    users ||--o{ ai_usage_events : "user_id"
    ai_usage_events {
        uuid id PK
        uuid user_id FK
        timestamptz created_at
    }

    image_uploads {
        uuid id PK
        uuid uploader_id FK
        varchar storage_key UK
        varchar content_type
        int size_bytes
        timestamptz created_at
        timestamptz expires_at
    }
```

テーブル: 主要 5 テーブル＋ `image_uploads`（D1）＋ `ai_usage_events`（AI-01-L）【確定】。`item_clusters`（ML）は対象外。

---

## 3. Enum の管理【確定（D2）】

| Enum | 値 | 使用列 |
| --- | --- | --- |
| `ItemCondition` | `new` / `like_new` / `good` / `fair` / `poor` / `very_poor` | `items.condition` |
| `ItemStatus` | `listed` / `reserved` / `sold` / `withdrawn` | `items.status` |
| `TransactionStatus` | `purchased` / `shipped` / `completed` / `cancelled` | `transactions.status` |

- **DB**: `VARCHAR(20) NOT NULL` + `CHECK (col IN (...))`。ネイティブ ENUM は値の変更のマイグレーションが扱いにくいため使わない。
- **Python**: `app/models/enums.py` に `enum.StrEnum` で定義し、モデル・Pydantic スキーマの両方から参照する（単一の定義元）。
- ORM の列は `String(20)` + `CheckConstraint`。`sqlalchemy.Enum` を使う場合は既定でメンバー名（`LISTED`）が保存されるため、
  使うなら `values_callable=lambda e: [m.value for m in e]`, `native_enum=False` を指定する（推奨は `String` + `CheckConstraint`）。
- Alembic の autogenerate は CHECK 制約の変更を検出しない。値の変更は手動でマイグレーションを書く（事前承認が必要）。

---

## 4. 外部キーの削除方針【確定（D7）】

| FK | 参照先 | ON DELETE | 理由 |
| --- | --- | --- | --- |
| `items.seller_id` | `users.id` | RESTRICT | 取引履歴の整合性。ユーザー削除 API は提供しない |
| `items.category_id` | `categories.id` | RESTRICT | 使用中のカテゴリは削除させない |
| `item_images.item_id` | `items.id` | CASCADE | 画像は商品の従属データ |
| `transactions.item_id` | `items.id` | RESTRICT | 取引履歴を消さない |
| `transactions.buyer_id` | `users.id` | RESTRICT | 同上 |
| `ai_usage_events.user_id` | `users.id` | RESTRICT | 利用履歴を保持（§5.7） |
| `image_uploads.uploader_id` | `users.id` | CASCADE | 未紐付けの一時データ |

- CASCADE で消えるのは DB 行だけで、GCS のオブジェクトは消えない（§9.6 の回収で処理）。
- 退会・データ削除はスコープ外。

---

## 5. テーブル定義

### 5.1 users【確定】

| 列 | 型 | NULL | 既定 | 制約・備考 |
| --- | --- | --- | --- | --- |
| id | UUID | NO | uuid4 | PK |
| firebase_uid | VARCHAR(128) | NO | | **UNIQUE**。検証済み ID トークンの `uid`。API で公開しない |
| display_name | VARCHAR(50) | NO | | 空白のみ不可 |
| created_at | TIMESTAMPTZ | NO | now() | |
| updated_at | TIMESTAMPTZ | NO | now() | |

- パスワード・メールアドレスは保存しない。
- `users` の行は、画像アップロード件数の上限確認でユーザー単位のロックにも使う（§9.2）。

```sql
CREATE TABLE users (
    id            UUID PRIMARY KEY,
    firebase_uid  VARCHAR(128) NOT NULL,
    display_name  VARCHAR(50)  NOT NULL,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_users_firebase_uid UNIQUE (firebase_uid),
    CONSTRAINT ck_users_display_name_not_blank CHECK (char_length(btrim(display_name)) > 0)
);
```

### 5.2 categories【確定（D6）】

| 列 | 型 | NULL | 既定 | 制約・備考 |
| --- | --- | --- | --- | --- |
| id | UUID | NO | uuid4 | PK |
| name | VARCHAR(50) | NO | | **UNIQUE** |
| sort_order | INTEGER | NO | 0 | `>= 0`。表示順。同値は name 順 |

- 階層なし。マスターデータは**初期マイグレーション内のデータ投入**で、**固定 UUID** で作成する。
- 初期カテゴリ（MerRec のカテゴリとの対応付けは ML 側のマッピングで調整し、ここでは固定しない）:

  | sort_order | name |
  | --- | --- |
  | 10 | レディース |
  | 20 | メンズ |
  | 30 | キッズ・ベビー |
  | 40 | 本・音楽・ゲーム |
  | 50 | ホビー・グッズ |
  | 60 | 家電・スマホ・カメラ |
  | 70 | インテリア・生活雑貨 |
  | 80 | コスメ・美容 |
  | 90 | スポーツ・アウトドア |
  | 100 | ハンドメイド |
  | 999 | その他 |

```sql
CREATE TABLE categories (
    id          UUID PRIMARY KEY,
    name        VARCHAR(50) NOT NULL,
    sort_order  INTEGER     NOT NULL DEFAULT 0,
    CONSTRAINT uq_categories_name UNIQUE (name),
    CONSTRAINT ck_categories_sort_order_non_negative CHECK (sort_order >= 0)
);
```

### 5.3 items【確定】

| 列 | 型 | NULL | 既定 | 制約・備考 |
| --- | --- | --- | --- | --- |
| id | UUID | NO | uuid4 | PK |
| seller_id | UUID | NO | | FK → users（RESTRICT）。**作成後は変更しない** |
| category_id | UUID | NO | | FK → categories（RESTRICT） |
| name | VARCHAR(100) | NO | | 空白のみ不可 |
| description | VARCHAR(2000) | NO | | 空白のみ不可 |
| brand | VARCHAR(100) | YES | NULL | 空文字は API で NULL に正規化 |
| condition | VARCHAR(20) | NO | | `ItemCondition` |
| price | INTEGER | NO | | 1〜9,999,999 |
| status | VARCHAR(20) | NO | `'listed'` | `ItemStatus` |
| created_at | TIMESTAMPTZ | NO | now() | |
| updated_at | TIMESTAMPTZ | NO | now() | |

```sql
CREATE TABLE items (
    id           UUID PRIMARY KEY,
    seller_id    UUID          NOT NULL REFERENCES users (id)      ON DELETE RESTRICT,
    category_id  UUID          NOT NULL REFERENCES categories (id) ON DELETE RESTRICT,
    name         VARCHAR(100)  NOT NULL,
    description  VARCHAR(2000) NOT NULL,
    brand        VARCHAR(100),
    condition    VARCHAR(20)   NOT NULL,
    price        INTEGER       NOT NULL,
    status       VARCHAR(20)   NOT NULL DEFAULT 'listed',
    created_at   TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CONSTRAINT ck_items_name_not_blank        CHECK (char_length(btrim(name)) > 0),
    CONSTRAINT ck_items_description_not_blank CHECK (char_length(btrim(description)) > 0),
    CONSTRAINT ck_items_brand_not_blank       CHECK (brand IS NULL OR char_length(btrim(brand)) > 0),
    CONSTRAINT ck_items_condition CHECK (condition IN ('new','like_new','good','fair','poor','very_poor')),
    CONSTRAINT ck_items_status    CHECK (status IN ('listed','reserved','sold','withdrawn')),
    CONSTRAINT ck_items_price_range CHECK (price BETWEEN 1 AND 9999999)
);
CREATE INDEX ix_items_status_created_at             ON items (status, created_at);
CREATE INDEX ix_items_category_id_status_created_at ON items (category_id, status, created_at);
CREATE INDEX ix_items_status_price                  ON items (status, price);
CREATE INDEX ix_items_seller_id_created_at          ON items (seller_id, created_at);
```

### 5.4 item_images【確定】

| 列 | 型 | NULL | 既定 | 制約・備考 |
| --- | --- | --- | --- | --- |
| id | UUID | NO | uuid4 | PK |
| item_id | UUID | NO | | FK → items（CASCADE） |
| storage_key | VARCHAR(255) | NO | | **UNIQUE**。GCS のオブジェクト名（`images/{uuid4}.{jpg\|png\|webp}`）。**URL（署名付き URL を含む）は保存しない** |
| sort_order | SMALLINT | NO | | 0〜4。0 がサムネイル |
| created_at | TIMESTAMPTZ | NO | now() | |

- **1 商品あたり 1〜5 枚**（A7）。
  - 上限 5 枚は DB でも保証する: `UNIQUE (item_id, sort_order)` ＋ `CHECK (sort_order BETWEEN 0 AND 4)`。
  - **下限 1 枚はサービス層で保証する**（行をまたぐ制約は CHECK で書けないため）。商品の作成・更新・デモデータ投入のすべてで 1 枚以上にする。
    デモデータを直接 DB に投入する場合も、画像を 1 枚以上用意する。

```sql
CREATE TABLE item_images (
    id           UUID PRIMARY KEY,
    item_id      UUID         NOT NULL REFERENCES items (id) ON DELETE CASCADE,
    storage_key  VARCHAR(255) NOT NULL,
    sort_order   SMALLINT     NOT NULL,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_item_images_storage_key UNIQUE (storage_key),
    CONSTRAINT uq_item_images_item_id_sort_order UNIQUE (item_id, sort_order),
    CONSTRAINT ck_item_images_sort_order_range CHECK (sort_order BETWEEN 0 AND 4)
);
```

> **画像の並べ替え**: 差し替えは「既存行を DELETE → `db.flush()` → 新しい行を INSERT」で行う。
> SQLAlchemy の Unit of Work は INSERT を DELETE より先に発行するため、`flush()` を挟まないと UNIQUE 制約に違反する。

### 5.5 transactions【確定】

| 列 | 型 | NULL | 既定 | 制約・備考 |
| --- | --- | --- | --- | --- |
| id | UUID | NO | uuid4 | PK |
| item_id | UUID | NO | | FK → items（RESTRICT） |
| buyer_id | UUID | NO | | FK → users（RESTRICT） |
| price | INTEGER | NO | | **購入時点の `items.price` をサーバーが複写**。1〜9,999,999 |
| status | VARCHAR(20) | NO | `'purchased'` | `TransactionStatus` |
| created_at | TIMESTAMPTZ | NO | now() | 購入日時 |
| updated_at | TIMESTAMPTZ | NO | now() | |
| shipped_at | TIMESTAMPTZ | YES | NULL | |
| completed_at | TIMESTAMPTZ | YES | NULL | |
| cancelled_at | TIMESTAMPTZ | YES | NULL | |

- 出品者は `items.seller_id` から JOIN で求める（`seller_id` 列は持たない: D9）。キャンセル実行者は記録しない（D10）。
- 状態と日時の整合性を CHECK で保証する（D5）。

```sql
CREATE TABLE transactions (
    id            UUID PRIMARY KEY,
    item_id       UUID        NOT NULL REFERENCES items (id) ON DELETE RESTRICT,
    buyer_id      UUID        NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    price         INTEGER     NOT NULL,
    status        VARCHAR(20) NOT NULL DEFAULT 'purchased',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    shipped_at    TIMESTAMPTZ,
    completed_at  TIMESTAMPTZ,
    cancelled_at  TIMESTAMPTZ,
    CONSTRAINT ck_transactions_status CHECK (status IN ('purchased','shipped','completed','cancelled')),
    CONSTRAINT ck_transactions_price_range CHECK (price BETWEEN 1 AND 9999999),
    CONSTRAINT ck_transactions_shipped_at   CHECK ((shipped_at   IS NOT NULL) = (status IN ('shipped','completed'))),
    CONSTRAINT ck_transactions_completed_at CHECK ((completed_at IS NOT NULL) = (status = 'completed')),
    CONSTRAINT ck_transactions_cancelled_at CHECK ((cancelled_at IS NOT NULL) = (status = 'cancelled'))
);
-- 1 商品につき「キャンセル以外の取引」は最大 1 件（二重購入防止の最終防衛線。キャンセル後の再販売は許可）
CREATE UNIQUE INDEX uq_transactions_item_id_active
    ON transactions (item_id) WHERE status <> 'cancelled';
CREATE INDEX ix_transactions_item_id             ON transactions (item_id);
CREATE INDEX ix_transactions_buyer_id_created_at ON transactions (buyer_id, created_at);
```

```python
Index(
    "uq_transactions_item_id_active", "item_id", unique=True,
    postgresql_where=text("status <> 'cancelled'"),
    sqlite_where=text("status <> 'cancelled'"),
)
```

許可される状態と日時の組み合わせは次の 4 通りだけになる:

| status | shipped_at | completed_at | cancelled_at |
| --- | --- | --- | --- |
| purchased | NULL | NULL | NULL |
| shipped | 値 | NULL | NULL |
| completed | 値 | 値 | NULL |
| cancelled | NULL | NULL | 値 |

### 5.6 image_uploads【確定（D1）】

商品登録前にアップロードされた「未紐付け画像」を管理する。

| 列 | 型 | NULL | 既定 | 制約・備考 |
| --- | --- | --- | --- | --- |
| id | UUID | NO | uuid4 | PK。`POST /api/images` が返す `id`（＝出品時の `image_ids`） |
| uploader_id | UUID | NO | | FK → users（CASCADE）。**所有者** |
| storage_key | VARCHAR(255) | NO | | **UNIQUE**。GCS のオブジェクト名 |
| content_type | VARCHAR(50) | NO | | **保存後（再エンコード後）の形式**: `image/jpeg` / `image/png` / `image/webp` |
| size_bytes | INTEGER | NO | | **保存後のバイト数**。1〜5,242,880 |
| created_at | TIMESTAMPTZ | NO | now() | |
| expires_at | TIMESTAMPTZ | NO | | `created_at + 24 時間` |

```sql
CREATE TABLE image_uploads (
    id            UUID PRIMARY KEY,
    uploader_id   UUID         NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    storage_key   VARCHAR(255) NOT NULL,
    content_type  VARCHAR(50)  NOT NULL,
    size_bytes    INTEGER      NOT NULL,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    expires_at    TIMESTAMPTZ  NOT NULL,
    CONSTRAINT uq_image_uploads_storage_key UNIQUE (storage_key),
    CONSTRAINT ck_image_uploads_content_type CHECK (content_type IN ('image/jpeg','image/png','image/webp')),
    CONSTRAINT ck_image_uploads_size_bytes CHECK (size_bytes BETWEEN 1 AND 5242880),
    CONSTRAINT ck_image_uploads_expires_after_created CHECK (expires_at > created_at)
);
CREATE INDEX ix_image_uploads_uploader_id_expires_at ON image_uploads (uploader_id, expires_at);
CREATE INDEX ix_image_uploads_expires_at             ON image_uploads (expires_at);
```

- 保存されるのは、Pillow で実際にデコードして検証し、EXIF Orientation を反映してから再エンコードしたデータだけ
  （入力・保存後とも 5 MiB 以下、総画素数 20,000,000 以下、JPEG / PNG / WebP、MPO 形式の JPEG は主画像のみ保存、アニメーション不可、EXIF・位置情報等のメタデータは除去）。
  検証の詳細と異常系は [api-contract.md I7](api-contract.md#i7-post-apiimages--画像アップロード)。
- 未紐付け画像の URL は発行しない（第三者に公開しない）。紐付け後の画像は、公開可能な商品の画像だけを
  レスポンスのたびに 15 分の署名付き URL で配信する（URL は DB に保存しない。[api-contract.md §2.1](api-contract.md#21-画像-url署名付き-url)）。

#### 未紐付け画像の状態

状態は**行の有無と `expires_at`** で表し、状態列は持たない。

| 状態 | 条件 | 紐付け | 上限の件数に数える | 次の状態 |
| --- | --- | --- | --- | --- |
| 有効 | 行あり・`expires_at > now()` | 本人のみ可 | 数える | 紐付け済み／期限切れ |
| 期限切れ | 行あり・`expires_at <= now()` | 不可 | 数えない | 回収済み |
| 紐付け済み | 行なし（`item_images` に同じ `storage_key` の行がある） | — | — | — |
| 回収済み | 行なし（どこからも参照されない） | — | — | GCS から削除 |

**画像の処理権の原則**: `image_uploads` の行を `DELETE … RETURNING` で**実際に削除できたトランザクションだけ**が、
その画像を「紐付ける」または「GCS から削除する」権利を持つ。商品登録と期限切れの回収の両方がこの原則に従うため、
同じ画像が両方で処理されることはない（§9.4）。

### 5.7 ai_usage_events【確定（AI-01-L）】

利用枠の確保 1 回につき 1 行を記録する。商品名・プロンプト・生成文章は保存しない。
現行仕様にユーザー削除 API はなく、退会・データ削除は対象外のため、外部キーは `ON DELETE RESTRICT` とする。利用履歴の定期削除は未実装。

```sql
CREATE TABLE ai_usage_events (
    id UUID PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_ai_usage_events_user_id_created_at ON ai_usage_events (user_id, created_at);
CREATE INDEX ix_ai_usage_events_created_at ON ai_usage_events (created_at);
```

Alembic revision `6c8914c57fbb`（down_revision `4f662c8e9ef3`）で追加する。1 段階の downgrade ではこのテーブルと利用履歴、関連インデックスを削除する。

---

## 6. 検索用インデックス

| インデックス | 用途 |
| --- | --- |
| `ix_items_status_created_at` | 新着順の一覧（`status='listed'` + `ORDER BY created_at DESC`） |
| `ix_items_category_id_status_created_at` | カテゴリ絞り込み＋新着順 |
| `ix_items_status_price` | 価格順・価格帯の絞り込み |
| `ix_items_seller_id_created_at` | ユーザーの出品一覧・出品者側の取引一覧（JOIN） |
| `ix_transactions_item_id` | 商品の取引履歴・出品者側の取引一覧・`item_id` での取引の絞り込み |
| `ix_transactions_buyer_id_created_at` | 購入者側の取引一覧 |
| `uq_transactions_item_id_active` | 二重購入防止（部分一意） |
| `ix_image_uploads_uploader_id_expires_at` | 本人の有効な未紐付け件数の確認 |
| `ix_image_uploads_expires_at` | 期限切れの回収 |

- キーワード検索（`q`）は `ILIKE '%…%'`。初期は `pg_trgm` を導入しない（D8）。

---

## 7. 同時実行制御・状態遷移【確定】

### 7.1 基本方針
- **状態を条件に含めた条件付き UPDATE**（`UPDATE … WHERE status = 期待値 RETURNING …`）を基本とする。
  PostgreSQL（READ COMMITTED）は行ロックを取得してから WHERE を再評価するため、同時に実行されても条件を満たすのは 1 件だけになる。
- **更新件数を必ず確認する**。期待した件数（1 件）でなければ、後続の処理に進まず例外を送出し、トランザクション全体を rollback する。
- **ロック順序は常に `items` → `transactions`**。商品と取引の両方を更新する処理は、先に商品の行をロックする。
  発送は取引だけを更新し、取引のロック取得後に商品のロックを要求しない（逆順のロックが発生しない）。
- 例外の送出 → `get_db` が rollback する（commit しない限り変更は確定しない）。

### 7.2 更新件数と失敗時の扱い

| 処理 | 文 | 成功条件 | 0 件・失敗のとき |
| --- | --- | --- | --- |
| 購入: 商品の予約 | `UPDATE items … WHERE status='listed' AND seller_id<>:buyer` | 1 件 | 原因を判定して 404 / 403 / 409（§7.3）、rollback |
| 購入: 価格照合 | `RETURNING price` と `expected_price` の比較 | 一致（または未指定） | 409 `price_changed`、rollback（予約も取り消される） |
| 購入: 取引の作成 | `INSERT INTO transactions` | 1 件 | 部分一意インデックス違反 → 409 `item_not_purchasable`、それ以外の制約違反 → 500。いずれも rollback |
| 発送 | `UPDATE transactions … WHERE status='purchased'` | 1 件 | 409 `invalid_transaction_status`、rollback |
| 完了: 取引 | `UPDATE transactions … WHERE status='shipped'` | 1 件 | 409 `invalid_transaction_status`、rollback（商品は更新しない） |
| キャンセル: 取引 | `UPDATE transactions … WHERE status='purchased'` | 1 件 | 409 `invalid_transaction_status`、rollback（商品は更新しない） |
| 完了・キャンセル: 商品 | `UPDATE items … WHERE status='reserved'` | 1 件 | 500（データ不整合。ログに型名と処理名のみ）、rollback |
| 出品取り消し | `UPDATE items … WHERE status='listed'` | 1 件 | 原因を判定して 404 / 403 / 409 / 204（冪等）、rollback |

### 7.3 購入（二重購入防止・同一トランザクションでの価格照合）

```text
BEGIN（リクエストの Session）
① row = UPDATE items
          SET status = 'reserved', updated_at = now()
        WHERE id = :item_id AND status = 'listed' AND seller_id <> :buyer_id
        RETURNING price
② row が 0 件 → 商品を SELECT して原因を判定し、例外（rollback）
      - 存在しない／withdrawn            → 404 not_found
      - seller_id = buyer_id              → 403 cannot_purchase_own_item
      - reserved / sold                   → 409 item_not_purchasable
③ expected_price が指定され、row.price と異なる → 409 price_changed（例外 → ① も rollback）
④ INSERT INTO transactions (id, item_id, buyer_id, price, status)
        VALUES (:id, :item_id, :buyer_id, row.price, 'purchased')
     ※ price は ① の RETURNING の値。クライアントの値（expected_price）は使わない
     ※ IntegrityError（uq_transactions_item_id_active）→ 409 item_not_purchasable
⑤ COMMIT（services が db.commit()）
```

- ① の UPDATE は商品の行ロックを取得する。出品者の価格変更（§7.6）と直列化されるため、③ で比較する価格は**取引に記録する価格と同一**になる。
- 価格照合を WHERE 条件に入れず ③ で比較するのは、409 の原因（状態か価格か）を区別するため。

### 7.4 発送・完了・キャンセル

```text
# 共通: 取引と商品を読み、当事者・役割を確認（当事者以外 404、役割違い 403）

# 発送（出品者）: 取引のみ更新
n = UPDATE transactions SET status='shipped', shipped_at=now(), updated_at=now()
     WHERE id=:id AND status='purchased'
n != 1 → 409 invalid_transaction_status
COMMIT

# 完了（購入者）／キャンセル（当事者）
SELECT 1 FROM items WHERE id=:item_id FOR UPDATE           -- ① items を先にロック
n = UPDATE transactions                                     -- ② 取引の条件付き UPDATE
       SET status='completed', completed_at=now(), updated_at=now()   -- キャンセル: 'cancelled', cancelled_at
     WHERE id=:id AND item_id=:item_id AND status='shipped'           -- キャンセル: status='purchased'
n != 1 → 409 invalid_transaction_status（商品は更新しない）
m = UPDATE items SET status='sold', updated_at=now()        -- ③ キャンセル: status='listed'
     WHERE id=:item_id AND status='reserved'
m != 1 → 500（rollback）
COMMIT
```

- 発送とキャンセルが同時に来た場合、どちらも `status='purchased'` が条件なので片方だけが成功し、もう片方は 409 になる。
  キャンセル側の取引 UPDATE が 0 件なら商品は更新されないため、**発送済みの取引の商品が販売中に戻ることはない**。
- 再購入後に**古い（キャンセル済みの）取引 ID** で完了・キャンセルを呼んでも、取引 UPDATE が 0 件になり 409 で終わるため、新しい取引の商品状態に影響しない。

### 7.5 状態遷移

```mermaid
stateDiagram-v2
    direction LR
    state "items.status" as I {
        [*] --> listed: 出品
        listed --> reserved: 購入
        reserved --> listed: 発送前キャンセル
        reserved --> sold: 取引完了
        listed --> withdrawn: 出品取り消し
        sold --> [*]
        withdrawn --> [*]
    }
    state "transactions.status" as T {
        [*] --> purchased: 購入
        purchased --> shipped: 発送（出品者）
        shipped --> completed: 受取確認（購入者）
        purchased --> cancelled: キャンセル（購入者 or 出品者）
        completed --> [*]
        cancelled --> [*]
    }
```

| 操作 | 実行者 | 取引 | 商品 |
| --- | --- | --- | --- |
| 出品 | 登録ユーザー | — | → listed |
| 購入 | 出品者以外の登録ユーザー | → purchased | listed → reserved |
| 発送 | 出品者 | purchased → shipped | reserved のまま |
| 完了 | 購入者 | shipped → completed | reserved → sold |
| キャンセル | 購入者・出品者 | purchased → cancelled | reserved → listed |
| 出品取り消し | 出品者 | — | listed → withdrawn |

- **商品と取引の対応（不変条件）**: 商品が `reserved` ⇔ その商品に `purchased` か `shipped` の取引が 1 件だけある。
  `sold` ⇔ `completed` の取引が 1 件だけある。`listed` / `withdrawn` ⇔ キャンセル以外の取引がない。
  この不変条件は §7.3・§7.4 の同一トランザクション内の更新と部分一意インデックスで保たれる。
- `withdrawn` からの再出品、`shipped` 以降のキャンセルは提供しない（A6）。

### 7.6 商品の編集・取り消し

```text
SELECT … FROM items WHERE id=:id FOR UPDATE   -- 出品者か・status='listed' かを確認してから更新
```

- 編集中に購入が来た場合、購入側の UPDATE はロック解放まで待ち、編集後の価格で③の照合が行われる。
- 取り消しと購入が同時に来た場合、一方だけが成功する（取り消し後の購入は 404、購入後の取り消しは 409 `item_not_editable`）。

### 7.7 キャンセル後の再販売
- キャンセルで商品は `listed` に戻り、再び購入できる。キャンセル済みの取引は履歴として残る。
- 部分一意インデックス `WHERE status <> 'cancelled'` により、キャンセル済みの取引が何件あっても新しい取引を 1 件作成できる。
  `completed` は一意制約の対象に残るため、売却済み商品は再購入できない。
- 再販売時の価格は、その時点の `items.price`。

---

## 8. 商品画像の紐付け【確定】

### 8.1 商品登録（`POST /api/items`）

```text
BEGIN
① カテゴリの存在確認（なければ 400 invalid_category）
② INSERT items（status='listed'）→ flush
③ rows = DELETE FROM image_uploads
          WHERE id = ANY(:image_ids) AND uploader_id = :me AND expires_at > now()
          RETURNING id, storage_key
④ len(rows) != len(image_ids) → 400 invalid_image（例外 → ②③ も rollback。画像は未紐付けのまま残る）
⑤ rows を image_ids の順に並べ直し、INSERT item_images (item_id, storage_key, sort_order = 0..n-1)
⑥ COMMIT
```

- **所有権**: `uploader_id = 自分` を条件に含めるので他人の画像は紐付けられない。存在しない・他人の・期限切れ・使用済みは
  すべて同じ 400 `invalid_image` とし、他人の画像 ID の存在を推測させない。
- **ID と storage_key の対応**: `RETURNING id, storage_key` で返った行を入力の `image_ids` の順に並べ直す（`RETURNING` の順序は保証されないため）。
- **同一画像の多重利用**: 同じ画像 ID を使う 2 つのリクエストが同時に来ても、`DELETE … RETURNING` が行を返すのは一方だけ。
  もう一方は ④ で 400 `invalid_image` になる。
- 商品登録は DB だけで完結する（GCS を操作しない）。

### 8.2 商品の画像差し替え（`PATCH /api/items/{item_id}` の `image_ids`）

```text
BEGIN
① SELECT … FROM items WHERE id=:item_id FOR UPDATE（出品者・listed を確認）
② existing = SELECT id, storage_key FROM item_images WHERE item_id = :item_id
③ 入力 ID のうち existing に含まれるもの → 既存画像（この商品に所属するものだけ）
   それ以外 → §8.1 ③ と同じ DELETE … RETURNING で未紐付け画像として取得
④ 解決できない ID が 1 つでもあれば 400 invalid_image（rollback）
⑤ removed = existing のうち入力に含まれない画像の storage_key
⑥ DELETE FROM item_images WHERE item_id = :item_id → flush → 入力順に INSERT
⑦ COMMIT
⑧ commit の成功を確認できた場合のみ、removed の GCS オブジェクトを削除（§9.5）
```

- 他の商品の `ItemImage.id` を指定しても ② に含まれず、③ の未紐付け画像の検索でも見つからないため 400 `invalid_image` になる。

---

## 9. 未紐付け画像・DB と GCS の整合性【確定】

### 9.1 基本ルール
1. **GCS のオブジェクトを参照する DB 行（`item_images` または `image_uploads`）が存在する可能性がある間は、オブジェクトを削除しない。**
2. **作成は「GCS → DB」、削除は「DB の commit 成功 → GCS」の順**。途中で失敗して残るのは
   「どの行からも参照されない GCS オブジェクト（孤立オブジェクト）」だけで、画像切れ（行はあるのにオブジェクトがない）は起こらない。
3. **即時の補償削除（GCS の削除）は、DB の rollback が確実な場合だけ行う。**
   `db.commit()` の呼び出し自体が例外になった場合（通信障害など）は commit の成否が不明なので、**GCS を削除せず保持**し、§9.6 の回収に任せる。
4. 孤立オブジェクトは後で回収する（利用者への影響はなく、ストレージ料金がわずかにかかるだけ）。

| 失敗の時点 | DB の状態 | GCS の扱い |
| --- | --- | --- |
| `db.commit()` を呼ぶ前に例外（検証エラー、上限超過、INSERT の失敗等） | rollback が確実 | 即時削除してよい（失敗しても回収対象） |
| `db.commit()` が例外（接続断・タイムアウト等） | **不明** | 削除しない。§9.6 の回収で DB を再確認して判断 |
| `db.commit()` が成功 | 確定 | 削除対象があればここで削除 |

### 9.2 アップロード（`POST /api/images`）

```text
① 入力の検証と再エンコード（api-contract.md I7。ここまでは GCS・DB を操作しない）
② 事前確認（ロックなし）: 本人の有効な未紐付けが 20 件以上なら 409 upload_limit_exceeded（GCS へのアップロードを省く）
③ GCS にアップロード（新しいキー、if_generation_match=0 で上書き禁止）。失敗 → 503 storage_unavailable
④ BEGIN
   SELECT 1 FROM users WHERE id = :me FOR NO KEY UPDATE       -- ユーザー単位のロック
   n = SELECT count(*) FROM image_uploads WHERE uploader_id = :me AND expires_at > now()
   n >= 20 → 例外 409 upload_limit_exceeded
   INSERT image_uploads (…, expires_at = now() + interval '24 hours')
⑤ COMMIT
⑥ ④ で例外（commit 前）→ rollback が確実なので ③ のオブジェクトを削除（ベストエフォート）してから例外を返す
   ⑤ の commit が例外 → 成否不明なので削除しない（500 / 503 を返し、§9.6 で回収）
```

- ④ のロックにより、**同じユーザーの同時アップロードでも 20 件を超えない**（件数の確認と INSERT が直列化される）。
  ② は無駄なアップロードを減らすための事前確認で、正しさは ④ が保証する。
- ロック順序は `users` → `image_uploads`。`FOR NO KEY UPDATE` は同じ行への同種のロックと競合するが、商品登録（§8.1）の外部キー参照で取得する `FOR KEY SHARE` とは競合しない。

### 9.3 有効期限
- アップロードから **24 時間**。期限切れの画像は新しい商品に紐付けられない（§8.1 ③ の条件）。
- 期限切れの行は件数の上限に数えない。

### 9.4 期限切れ画像の回収と、商品登録との競合

```text
① BEGIN
   rows = DELETE FROM image_uploads
           WHERE id IN (SELECT id FROM image_uploads
                         WHERE expires_at < now() - interval '1 hour'
                         ORDER BY expires_at LIMIT 100)
           RETURNING id, storage_key
② COMMIT
③ commit の成功を確認できた場合のみ、rows の storage_key の GCS オブジェクトを削除
④ GCS の削除に失敗したオブジェクトは孤立オブジェクトとして §9.6 で回収
```

- **商品登録と回収の両方が「行の DELETE」で処理権を取得する**（§5.6 の原則）。同じ行を同時に DELETE しようとした場合、
  後の DELETE は先のトランザクションの終了を待ち、行がなくなっていれば 0 件になる。
  - 商品登録が先 → 回収側の DELETE は 0 件。GCS は削除されない（商品の画像は消えない）。
  - 回収が先 → 商品登録側の DELETE が 0 件になり 400 `invalid_image`。画像は紐付けられない。
- `now()` はトランザクション開始時刻なので、期限直前に始まった商品登録が期限直後に紐付けを行うことがある。
  回収側は **`expires_at < now() - 1 時間`** の猶予を設け、境界付近の競合が起きないようにする。

### 9.5 画像の削除（差し替えで外れた画像）
- §8.2 の ⑦ の commit が成功した後にだけ GCS を削除する。
- GCS の削除が失敗しても API は成功を返す（孤立オブジェクトとして回収）。
- commit が成否不明の例外になった場合は削除しない（行が残っていれば画像は表示され続け、行が消えていれば孤立オブジェクトとして回収）。
- 出品取り消し（withdrawn）では画像を削除しない。

### 9.6 孤立オブジェクトの回収

```text
① GCS の images/ 配下のオブジェクトを一覧（作成から 2 時間以上経過したものだけ）
② 100 件ずつ、1 つの SQL 文で両テーブルを同時に確認（同一スナップショット）:
     SELECT storage_key FROM item_images   WHERE storage_key = ANY(:keys)
     UNION ALL
     SELECT storage_key FROM image_uploads WHERE storage_key = ANY(:keys)
③ どちらにも存在しないキーのオブジェクトだけを削除
```

- **1 つの SQL 文で両テーブルを確認する**ので、`image_uploads` → `item_images` の移動（§8.1、同一トランザクション）の途中でも、
  どちらか一方に必ず見える。
- **2 時間の猶予**: DB 行の作成はアップロード直後（リクエスト中）にしか起こらないため、作成から 2 時間を超えて参照されていない
  オブジェクトが後から参照されることはない。commit の成否が不明だったオブジェクトも、行が存在すれば ② で見つかり削除されない。
- **アップロードの処理期限**: アップロード開始（GCS への書き込み開始）から DB 登録の完了（§9.2 ⑤ の commit）までの処理期限を設け、
  回収の猶予（2 時間）より**十分短く**制限する（例: 数分）。処理期限を超えたアップロードは DB 登録を行わずに失敗させ、
  **期限を過ぎた後から DB 登録を完了させない**（例: commit の直前に開始時刻からの経過時間を確認し、超えていれば rollback する。
  DB の文タイムアウトを処理期限内に収める）。これにより「2 時間を超えて参照されていないオブジェクトは後から参照されない」という前提を保つ。
  具体的な処理期限と実装は BE-03 が決定する。新しい管理テーブルや分散ロックは導入しない。
- 実行方法: 管理者用スクリプト `backend/scripts/cleanup_images.py`（BE-03）。**既定は削除しない確認モードとし、これを維持する**（`--execute` を指定した場合だけ削除）。
  §9.4 と §9.6 を順に実行する。本番の DB・GCS に対する実行は別途承認された手順でのみ行う。定期実行（Cloud Scheduler 等）は今回は行わない。

### 9.7 異常系のまとめ

| 異常系 | 処理順序 | 復旧方法 |
| --- | --- | --- |
| GCS アップロード成功後の DB 処理失敗（commit 前） | GCS → DB（rollback） | 即時に GCS を削除。失敗しても §9.6 で回収 |
| commit の成否が通信障害で不明 | GCS → DB（不明） | GCS を削除しない。§9.6 が DB を再確認し、行があれば保持、なければ削除 |
| 画像削除時の DB と GCS の不整合 | DB commit → GCS | GCS の削除失敗は §9.6 で回収。DB 行があるのにオブジェクトがない状態は作らない |
| 商品登録と期限切れ画像の回収の競合 | どちらも行の DELETE で処理権を取得 | 一方だけが成功（§9.4）。回収は 1 時間の猶予つき |
| 複数リクエストによる同一画像の紐付け | `DELETE … RETURNING` | 一方だけが成功、他方は 400 `invalid_image`（§8.1） |
| 孤立した GCS オブジェクト | — | §9.6（2 時間の猶予、1 文で両テーブルを確認） |

---

## 10. Alembic の運用【確定】

| ルール | 内容 |
| --- | --- |
| 初期マイグレーション | **DB-01 だけが作成する**。主要 5 テーブル＋`image_uploads`＋カテゴリの初期データを **1 つの revision** にまとめる |
| 他タスク | revision を作成しない。スキーマ変更が必要になったら報告し、承認後に担当者を 1 人決めて直列に作成する |
| head の確認 | マージ前に `alembic heads` が 1 つであることを確認する |
| head が分岐したとき | **未共有（未 push）かつどの DB にも未適用の revision に限り** `down_revision` を付け替える。共有済み・適用済みの revision は書き換えず `alembic merge` で統合する |
| ファイル名 | 既存の `file_template`（日時＋rev＋slug） |
| CHECK 制約・部分インデックス | autogenerate が検出しない／不完全なので、手書きで追加・確認する |

### 10.1 DB-01 の検証要件（マージ前必須）

**実 PostgreSQL 16 での検証を必須とする。SQLite だけの検証では DB-01 のマージ条件を満たさない。**

- 環境: **隔離されたローカル環境**（共有の docker compose DB とは別の使い捨てコンテナ・別ポート・ボリュームなし。
  既存の `MIGRATION_TEST_PG_PORT` と同じ方式）。本番 DB（Cloud SQL）は使用しない。
- 通常の CI（SQLite）では skip してよいが、**PR に実行コマンドと結果を記載する**。

| # | 検証項目 | 確認方法の例 |
| --- | --- | --- |
| 1 | `upgrade head` | 空の DB に適用できる |
| 2 | `downgrade`（`base` まで） | すべてのテーブル・インデックスが削除される |
| 3 | 再 `upgrade head` | 再適用できる |
| 4 | テーブルと制約の永続化 | 別の接続から `information_schema` / `pg_indexes` / `pg_constraint` で確認 |
| 5 | `Base.metadata` との整合性 | `alembic check`（差分なし） |
| 6 | 外部キー制約 | 存在しない `seller_id` 等の INSERT が失敗。RESTRICT / CASCADE の動作 |
| 7 | CHECK 制約 | 価格 0・10,000,000、未定義の status、状態と日時の不整合、`sort_order` 5 が失敗 |
| 8 | UNIQUE 制約 | `firebase_uid`・`categories.name`・`storage_key`・`(item_id, sort_order)` の重複が失敗 |
| 9 | 部分一意インデックス | 有効取引の 2 件目が失敗し、キャンセル済みの後には作成できる |
| 10 | Alembic の head が単一 | `alembic heads` の出力が 1 行 |
| 11 | 制約名 | 生成された制約名が本書と一致（§1.1） |
| 12 | カテゴリ初期データ | 固定 UUID で投入され、downgrade で削除される |

BE-04 の実 PostgreSQL での同時実行テストは [architecture.md §9.2](architecture.md#92-be-04-の実-postgresql-同時実行テストマージ前必須) を参照。

---

## 11. 承認記録

ARCH-01 の提案 D1〜D10 はすべて全体管理側で承認済み。

| # | 事項 | 状態 |
| --- | --- | --- |
| D1 | `image_uploads` テーブルの追加 | 承認済み |
| D2 | Enum を `VARCHAR(20)` + CHECK で管理 | 承認済み |
| D3 | `display_name` 50、`categories.name` 50、`storage_key` 255、`firebase_uid` 128 | 承認済み |
| D4 | 価格の範囲 1〜9,999,999 円（商品・取引・照合価格で共通） | 承認済み |
| D5 | `transactions` の日時と状態の整合性 CHECK | 承認済み |
| D6 | `categories.name` の UNIQUE・初期カテゴリを固定 UUID でマイグレーションに含める | 承認済み |
| D7 | 業務データを物理削除しない・FK は RESTRICT（画像のみ CASCADE） | 承認済み |
| D8 | `pg_trgm` は初期導入しない | 承認済み |
| D9 | `transactions.seller_id` を追加しない | 承認済み |
| D10 | `cancelled_by` を持たない | 承認済み |

## 12. 全体管理側の判断が必要な事項（DB）

なし（ARCH-01-R1 で追加した事項は承認済み仕様の具体化に限る。全体の一覧は [architecture.md §12](architecture.md#12-全体管理側の判断が必要な事項)）。
