# 次世代フリマアプリ — バックエンド（UTTC Hackathon 2026 / AIコース）

FastAPI（Python）製の API サーバーです。Cloud Run にデプロイし、Cloud SQL（PostgreSQL）と Gemini API（Vertex AI 経由）に接続します。

- フロントエンドのリポジトリ: https://github.com/kai1277/uttc-hackathon

## 公開URL

| 対象 | URL |
| --- | --- |
| フロントエンド（Vercel） | https://uttc-hackathon-jet.vercel.app |
| バックエンド（Cloud Run） | https://furima-api-qzr7rlwwba-an.a.run.app （`/health`, `/health/db`, `/health/gemini`, `/docs`） |

## 技術スタック

| レイヤー | 採用技術 | デプロイ先 |
| --- | --- | --- |
| バックエンド | Python 3.12 + FastAPI + SQLAlchemy | **Cloud Run** |
| データベース | PostgreSQL 16 | **Cloud SQL** |
| AI API | Gemini（`google-genai`, Vertex AI 経由） | Vertex AI |
| 機械学習 | scikit-learn 等（[ml/README.md](ml/README.md)） | Cloud Run で推論 |
| CI | GitHub Actions（ruff / pytest） | — |

## アーキテクチャ

```
[Vercel] React ──fetch──▶ [Cloud Run] FastAPI (Python)
                              │   │
          Unix socket (/cloudsql)   │ Vertex AI (サービスアカウント認証)
                              ▼   ▼
                [Cloud SQL PostgreSQL]  [Gemini API]
          DB パスワードは Secret Manager から注入
```

## ディレクトリ構成

```
.
├── backend/                 # FastAPI（Dockerfile で Cloud Run にデプロイ）
│   ├── app/
│   │   ├── main.py          # アプリ生成・ミドルウェア・例外ハンドラー・ルーター登録
│   │   ├── config.py        # 環境変数による設定
│   │   ├── db.py            # Engine / Session Factory / DeclarativeBase
│   │   ├── errors.py        # 業務エラー（AppError 系）と例外ハンドラー（422 のサニタイズ含む）
│   │   ├── middleware.py    # 想定外の例外を安全な 500 に変換（CORS の内側）
│   │   ├── safe_logging.py  # 秘密情報をログに出さないための要約・フィルター
│   │   ├── openapi.py       # OpenAPI の 422 を共通エラーモデルに差し替え
│   │   ├── routers/         # エンドポイント（__init__.py の register_routers で登録）
│   │   ├── schemas/         # Pydantic の入出力型（errors.py: 共通エラーモデル）
│   │   ├── models/          # SQLAlchemy ORM モデル（Alembic の対象）
│   │   ├── dependencies/    # FastAPI の Depends（DB Session など）
│   │   └── integrations/    # 外部連携（Gemini など）
│   ├── migrations/          # Alembic マイグレーション（target.py: 接続先の安全確認）
│   ├── alembic.ini
│   └── tests/
├── ml/                      # 機械学習（準備中）
├── infra/                   # GCP 構築・デプロイスクリプト
├── docker-compose.yml       # ローカル用 PostgreSQL
└── .github/workflows/ci.yml
```

`services/`・`repositories/` は最初の業務機能を実装するタスクで作成します。

## ローカル開発

### 1. ローカル DB を起動する

```bash
# リポジトリのルートで（ホストの 5432 を使う）
docker compose up -d
docker compose ps            # db が running であることを確認
```

複数 Worktree で同時に作業する場合、`docker compose up` は 1 つの Worktree だけで実行し、DB コンテナを共有してください（5432 が競合するため）。

### 2. バックエンドをセットアップする（Worktree ごと）

```bash
cd backend
python3.12 -m venv .venv && source .venv/bin/activate   # 仮想環境は Worktree ごとに作る
pip install -r requirements-dev.txt
cp .env.example .env                                   # DATABASE_URL はローカルの docker compose を指す
```

### 3. マイグレーションを適用し、起動する

```bash
alembic -x target=local upgrade head        # ローカル DB に適用（下の「DB マイグレーション」参照）
uvicorn app.main:app --reload --port 8080   # 他の Worktree が 8080 を使っていれば --port 8081 など
```

### 4. 検証（CI と同じ）

```bash
ruff check .
pytest -q                    # DB・Gemini には接続しない（SQLite・モック・ローカルの uvicorn で検証）
```

### 5. ローカル DB を停止する（作業の最後に）

```bash
docker compose stop          # 停止（データは pgdata ボリュームに残る）
```

- 他の Worktree が DB を使っていないか確認してから停止してください。
- `docker compose down -v` はデータを削除するので使わないでください。

## DB マイグレーション（Alembic）

コマンドは `backend/` で実行します。**接続先は `-x target=...` で必ず明示します**（省略すると接続せずに停止します）。

| target | 接続先 | 用途 |
| --- | --- | --- |
| `local` | docker compose の DB（`postgres@localhost:5432/furima`）に固定 | 通常の開発 |
| `settings` | アプリの設定（`DATABASE_URL` / Cloud SQL の各値） | 別途承認された手順でのみ使う |

- `target=local` は、シェルから引き継いだ `DATABASE_URL`、`backend/.env`、`INSTANCE_CONNECTION_NAME` などを**一切参照しません**（Cloud SQL にフォールバックしません）。
- `-x db_url=...` で明示した場合も、ドライバー・ホスト（localhost / 127.0.0.1 / ::1）・ポート（5432）・DB 名（furima）・ユーザー（postgres）が docker compose の設定と一致しなければ、Engine を作る前に停止します。
- 接続後、Cloud SQL の特徴（`cloudsqlsuperuser` ロール）が見つかった場合もマイグレーションせずに停止します（Cloud SQL Auth Proxy が 5432 で動いている場合の対策）。
- 接続 URL やパスワードは表示しません。実際の接続先（`hostaddr`）もループバックに固定するので、`PGHOSTADDR` などの libpq 環境変数で接続先は変わりません。
- 実 PostgreSQL での永続化テストは、使い捨てコンテナ（compose とは別ポート・ボリュームなし）を起動したうえで `MIGRATION_TEST_PG_PORT=<port> pytest -q tests/test_migration_target.py` で実行できます（通常の `pytest -q` ではスキップ）。

```bash
alembic -x target=local current                                  # 適用済みリビジョンの確認
alembic -x target=local revision --autogenerate -m "add items"   # app/models の変更から生成
alembic -x target=local upgrade head                             # 最新まで適用
alembic -x target=local downgrade -1                             # 1 つ戻す
alembic -x target=local upgrade head --sql                       # 接続せずに SQL だけ出力（レビュー用）
alembic -x target=local check                                    # モデルと DB に差分がないか確認
```

1. `app/models/<name>.py` にモデルを定義し（`app.db.Base` を継承）、`app/models/__init__.py` で import する
2. `alembic -x target=local revision --autogenerate` で生成し、**生成ファイルを必ず目視で確認・修正**する
3. ローカル DB で `upgrade` → `downgrade -1` → `upgrade` が通ることを確認する
4. マイグレーションファイルをモデルの変更と同じコミットに含める

- 業務テーブルの追加・変更は事前に承認を得てから行います。共有のローカル DB へのマイグレーションも、他タスクに影響するため事前に報告します。
- 複数ブランチで同時にマイグレーションを作ると head が分岐します。マージ後に `alembic heads` で確認し、`alembic merge` か `down_revision` の付け替えで 1 本にしてください。
- **本番（Cloud SQL）へのマイグレーションは、別途承認された手順でのみ行います**（手順は未確定。自動適用はしません）。

## バックエンドの開発規約

詳細は [CLAUDE.md](CLAUDE.md) の「3. バックエンド固有のルール」を参照してください。要点:

- **責務**: router（入出力の受け渡し）→ services（ビジネスロジック・commit）→ repositories（DB アクセス）/ integrations（外部連携）。
- **DB Session**: エンドポイントの引数に `db: DbSession`（`app.dependencies.db`）を書くと、リクエスト単位の Session を受け取れます。repositories は commit せず、services がユースケースの区切りで `db.commit()` を呼びます。例外時は rollback、最後に必ず close されます。DB を使うエンドポイントは `def`（同期）で定義します。
- **エラー**: `app.errors` の `NotFoundError` / `ConflictError` などを raise すると共通形式で返ります。`message` / `details` はそのまま公開されるので、内部情報を入れないでください。
  ```json
  {"error": {"code": "not_found", "message": "商品が見つかりません", "details": null}}
  ```
  422 の `details` は `[{"loc": [...], "type": "...", "msg": "..."}]`（入力値は含まれません）。想定外の例外は 500 `internal_error` になり、ログには例外の型名・分類・スタック位置だけが出ます。ヘルスチェック API（`/health*`）は従来の `{"status", "detail"}` 形式のままです。
- **OpenAPI**: 422 は自動で共通エラーモデルになります。その他のエラーは `responses=error_responses(404, 409)`（`app.schemas.errors`）で載せます。
- **ルーター**: 業務 API は `/api` 配下です。`app/routers/<feature>.py` を作成し、`app/routers/__init__.py` の `register_routers` に 1 行追加します。
- **Gemini**: `app.integrations.gemini` の `GeminiDep`（`GeminiClient.generate_text`）を使います。タイムアウトは `GEMINI_TIMEOUT_SECONDS`（既定 30 秒）、自動リトライなし。失敗・タイムアウト時は 503 `ai_unavailable`。テストでは `app.dependency_overrides[get_gemini_client]` でフェイクに差し替え、実 API は呼びません。

## デプロイ

```bash
# GCP（初回のみ）: 環境固有の値は infra/env.local.sh に書く（.gitignore 済み）
echo 'export PROJECT_ID="<your-gcp-project-id>"' > infra/env.local.sh
gcloud auth login
bash infra/setup_gcp.sh
bash infra/deploy_backend.sh   # 表示された Cloud Run URL をフロントエンドの VITE_API_BASE_URL に設定
```
