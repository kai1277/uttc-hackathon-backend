# CLAUDE.md — uttc-hackathon-backend（バックエンド）

次世代フリマアプリ（UTTC Hackathon 2026 / AIコース）のバックエンドです。
このリポジトリで作業する Claude Code セッションは、以下の規約に必ず従ってください。

- フロントエンド: [uttc-hackathon](https://github.com/kai1277/uttc-hackathon)（React / Vercel）
- デプロイ: Cloud Run（`infra/deploy_backend.sh`）、DB: Cloud SQL（PostgreSQL 16）、AI: Gemini（Vertex AI 経由）
- **このリポジトリは PUBLIC です。** 書いたもの・出力したものはすべて公開される前提で扱ってください。

---

## 1. 共通ルール（フロントエンド・バックエンド共通）

### 並列開発（Git Worktree）
- Git Worktree を使い、**タスク単位**で並列開発する。1 タスク = 1 ブランチ = 1 Worktree。
- Worktree は両リポジトリの親ディレクトリにある `worktrees/` 配下に置く（例: `worktrees/backend/<task>`）。作成・削除はユーザーの指示があった場合のみ行う。
- **作業開始時に必ず以下を確認し、結果を把握してから作業する。**
  ```bash
  git branch --show-current
  git status
  git worktree list
  ```
- **割り当てられた Worktree 内のみで作業する。** 他の Worktree・メインのチェックアウト・フロントエンドリポジトリのファイルは編集しない。
- 担当範囲外の変更や、タスクに不要なリファクタリング・整形・リネームを行わない。

### 契約の変更は報告
- **API 契約（エンドポイント・リクエスト/レスポンス形式）、共通の Pydantic スキーマ、DB スキーマ（モデル・マイグレーション）**の変更が必要になった場合は、独断で変更せず、理由と変更案をユーザーに報告して判断を仰ぐ。
- フロントエンドが依存する既存エンドポイント（`/health`、`/health/db`、`/health/gemini` を含む）の互換性を壊さない。

### Git 操作
- ユーザーの許可なく `commit` / `push` / `merge` / `rebase` / `reset` を行わない。
- `git checkout -- .`、`git clean`、`git stash drop` などの作業内容を失う操作も行わない。

### 秘密情報
- `backend/.env`、`infra/env.local.sh`、サービスアカウントキー、DB パスワード、トークン、GCP プロジェクト ID などの環境固有値をコミット・出力しない（`.gitignore` 済みでも中身をログやレポートに貼らない）。
- 本番の DB パスワードは Secret Manager（`db-pass`）から注入される。コードや設定ファイルに書かない。
- 新しい環境変数を追加する場合は `backend/.env.example`（必要なら `infra/env.sh`）にプレースホルダーのみを記載する。

### 完了報告
実装完了後は、以下を報告する。
1. 変更内容（変更ファイルと要点）
2. テスト・検証結果（実行したコマンドと結果。失敗した場合はその出力）
3. 未解決事項・既知の制約
4. 他タスク・他リポジトリへの影響（API 契約、スキーマ、環境変数、デプロイ設定等）

### その他
- 既存の CI/CD（GitHub Actions `.github/workflows/ci.yml`）とインフラ構成（`infra/`、`backend/Dockerfile`、Cloud Run / Cloud SQL / Secret Manager）を尊重し、勝手に変更しない。
- 不要な依存関係の追加や過度な抽象化を避ける。依存を追加する場合は `requirements.txt`（本番）か `requirements-dev.txt`（開発のみ）を適切に選び、理由を報告する。
- 並列実行時は実行環境の競合に注意する（§5 参照）。

---

## 2. 技術スタック・コマンド

| 項目 | 内容 |
| --- | --- |
| 言語 | Python 3.12 |
| フレームワーク | FastAPI + SQLAlchemy 2.x（psycopg 3） |
| 設定 | pydantic-settings（`backend/app/config.py`、ローカルは `backend/.env`） |
| DB | PostgreSQL 16（ローカルは `docker-compose.yml`、本番は Cloud SQL） |
| AI | `google-genai`（Vertex AI、サービスアカウント認証） |
| Lint / Test | ruff（`backend/pyproject.toml`: line-length 100, rules E/F/I/B）、pytest |

```bash
docker compose up -d                 # ローカル DB（リポジトリのルートで）
cd backend
python3.12 -m venv .venv && source .venv/bin/activate   # Worktree ごとに作成
pip install -r requirements-dev.txt
cp .env.example .env
alembic -x target=local upgrade head # ローカル DB にマイグレーションを適用
uvicorn app.main:app --reload --port 8080
```

**検証（必須）:** 実装完了時は `backend/` で `ruff check .` と `pytest -q` を実行し、両方が通ることを確認する（CI と同じ内容）。テストは外部サービス（本番 DB・Gemini）に接続しない。

---

## 3. バックエンド固有のルール

### ディレクトリ構成
既存の `backend/`、`ml/`、`infra/` のトップレベル構成を維持する。

```
backend/app/
├── main.py           # FastAPI アプリ生成・ミドルウェア・例外ハンドラー・ルーター登録のみ
├── config.py         # 環境変数による設定
├── db.py             # Engine・Session Factory・DeclarativeBase（Base）
├── errors.py         # 業務エラー（AppError 系）と例外ハンドラー
├── middleware.py     # 想定外の例外を安全な 500 に変換する ASGI ミドルウェア
├── safe_logging.py   # ログ用の安全な例外要約・uvicorn.error のフィルター
├── openapi.py        # OpenAPI の 422 を共通エラーモデルに差し替え
├── routers/          # エンドポイント定義（入出力の受け渡しのみ）
├── schemas/          # Pydantic のリクエスト / レスポンス型（errors.py: 共通エラーモデル）
├── models/           # SQLAlchemy の ORM モデル
├── services/         # ビジネスロジック（未作成）
├── repositories/     # DB アクセス（未作成）
├── dependencies/     # FastAPI の Depends（DB セッション、認証など）
└── integrations/     # 外部サービス連携（Gemini、ML 推論の読み込み等）
```
- 共通基盤（DB Session・共通エラー・Gemini 連携・Alembic）は導入済み。`services/`・`repositories/` などは必要になったタスクで作成する（空ディレクトリを先回りで作らない）。
- **Router にビジネスロジックを集中させない。** Router → services → repositories / integrations の順に責務を分ける。
- リクエスト・レスポンスは Pydantic で型定義し、エンドポイントには `response_model` または戻り値型を付ける。ORM モデルをそのままレスポンスに返さない。

### ルーター登録
- 業務 API は `/api` 配下。`app/routers/<feature>.py` に `APIRouter` を定義し、`app/routers/__init__.py` の `register_routers` 内で `api_router.include_router(...)` を 1 行追加する。
- ヘルスチェック（`/health`、`/health/db`、`/health/gemini`）のパスとレスポンス形式（`{"status", "detail"}`）は変更しない。公開ヘルスチェックには DB バージョン・モデル名・プロジェクト ID・例外型名などの診断情報を含めず、`/health/gemini` から推論・SDK の初期化・認証などの外部通信を行わない（実推論の疎通確認は管理者用の `backend/scripts/check_gemini.py`）。
- `app.main:app`（Cloud Run / Docker の起動対象）と `create_app()` を維持する。ミドルウェアの順序（外側から CORS → UnhandledExceptionMiddleware）を変えない。

### DB Session とトランザクション
- **1 リクエスト = 1 Session。** エンドポイントの引数に `db: DbSession`（`app.dependencies.db`）を書いて受け取る。Session を自分で作らない。
- **repositories は commit しない**（`add` / `flush` / `select` のみ）。
- **services がユースケースの境界で `db.commit()` を明示的に呼ぶ**（読み取りのみなら不要）。commit しなかった変更は close 時に破棄される。
- 例外が発生すると `get_db` が rollback し、最後に必ず close する。`IntegrityError` などは services で捕捉し、`ConflictError` などの業務エラーに変換する。
- **同期の SQLAlchemy 操作を `async def` から直接呼ばない。** DB を使うエンドポイント・依存関数は `def`（同期）で定義する（FastAPI がスレッドプールで実行する）。

### DB スキーマ（Alembic）
- DB スキーマは **Alembic** で管理する（導入済み。`backend/alembic.ini`、`backend/migrations/`）。
- モデルは `app.db.Base` を継承して `app/models/<name>.py` に定義し、`app/models/__init__.py` で import する（Alembic の autogenerate が検出できるようにするため）。
- **ローカルのマイグレーションは必ず `alembic -x target=local ...` で実行する。** `target=local` は docker compose の DB（`postgres@localhost:5432/furima`）に固定され、シェルの `DATABASE_URL`・`backend/.env`・Cloud SQL 設定を参照しない。接続先が不一致なら接続前に停止する。
- `-x target=settings`（アプリの設定を使う）は、別途承認された手順でのみ使う。本番（Cloud SQL）へのマイグレーションを独断で実行しない。
- 生成したマイグレーションは必ず目視で確認し、ローカルで `upgrade` → `downgrade -1` → `upgrade` を確認する。共有のローカル DB への適用は事前に報告する。
- `Base.metadata.create_all()` 等によるアプリ起動時の暗黙的なスキーマ変更を行わない。
- スキーマ変更は §1 のとおり事前に報告する。

### エラーレスポンスとログ
- 業務エラーは `app.errors` の `AppError` 系（`NotFoundError`、`ConflictError`、`ForbiddenError` など）を raise する。レスポンスは共通形式 `{"error": {"code", "message", "details"}}`（モデルは `app.schemas.errors`）。
- **`AppError` の `message` と `details` はそのまま公開される。** 画面に表示してよい内容だけを渡し、例外メッセージ・SQL・接続情報・上流 API のエラー本文・トークン・ユーザーの入力値などの内部診断情報を渡さない。
- 422 の `details` は `loc`（公開してよいと確認できたフィールド名・配列インデックスのみ）・`type`・固定の `msg` だけを返す。入力値・入力由来のキー・Pydantic の `msg` / `ctx` を返さない。
- 想定外の例外は `UnhandledExceptionMiddleware` が 500 `internal_error`（固定メッセージ）に変換する。`HTTPException` の 5xx の `detail` も公開しない。
- OpenAPI: 422 は自動で共通エラーモデルになる。その他のエラーは `responses=error_responses(404, 409)` で記載する。
- **ログに秘密情報を出さない。** 例外メッセージ（`str(e)`）・SQL パラメーター・接続 URL・パスワード・トークン・上流 API の本文・ユーザー入力をログに書かない。ログには例外の型名・安全な分類・処理名・検証済みのステータス・リクエスト ID だけを出す（`app.safe_logging.exception_summary` / `classify_exception` を使う）。ロガーは `app.safe_logging.logger` を使う。

### Gemini 連携
- Gemini 呼び出しは `integrations/` に集約する（`app.integrations.gemini` の `GeminiDep` / `GeminiClient.generate_text`）。
- **Gemini のエラー詳細（HTTP ステータス、エラーメッセージ、スタックトレース）や秘密情報をレスポンスに含めない。** レスポンスには汎用的なメッセージ（業務 API は 503 `ai_unavailable`）や例外の型名のみを返す（`integrations/gemini.py` の `GeminiClient.generate_text` が参考実装）。上流のエラーメッセージ・本文はログにも出さず、型名・分類・検証済みのステータスのみを記録する。
- タイムアウトは `GEMINI_TIMEOUT_SECONDS`（既定 30 秒、SDK にはミリ秒で渡す）。無制限にしない。自動リトライは導入していない。
- テストでは Gemini を実際に呼ばず、モック化する（`app.dependency_overrides[get_gemini_client]` でフェイクに差し替える）。

### 機械学習（`ml/`）
- **学習処理と推論処理を分離する。** 学習は `ml/` のスクリプトで行い、バックエンドは学習済みモデルを読み込んで推論のみ行う。
- **API リクエストごとに学習しない。** モデルは起動時または初回利用時に 1 度だけ読み込み、使い回す。
- モデルの評価指標・学習条件（データ、サンプリング、ハイパーパラメータ、乱数シード）・再現手順を `ml/README.md` 等に記録する。
- 生データ（`ml/data/`）と `ml/models/*.joblib` は git 管理外（`.gitignore` 済み）。データセットの規約に従い、データ本体をコミットしない。
- 予定タスクと手法は `ml/README.md` を参照（教師あり: 出品価格予測、教師なし: 商品クラスタリング）。

---

## 4. 本番環境・クラウドの扱い

- **本番 DB（Cloud SQL）やクラウドインフラに対する破壊的操作を行わない。** 例: テーブルの DROP / TRUNCATE、データ削除、Cloud SQL インスタンス・Cloud Run サービス・シークレット・IAM の削除や変更。
- `infra/setup_gcp.sh`、`infra/deploy_backend.sh`、`gcloud` コマンドによるデプロイや設定変更は、ユーザーの明示的な指示がある場合のみ実行する。
- テスト・開発はローカル DB（docker compose）を使い、本番 DB に接続しない。

---

## 5. 実行環境の競合に注意

| 用途 | デフォルトポート |
| --- | --- |
| バックエンド（uvicorn） | 8080 |
| PostgreSQL（docker compose） | 5432 |
| フロントエンド（Vite） | 5173 |

- 複数 Worktree で同時にバックエンドを起動する場合は `--port 8081` のようにポートをずらす。
- `docker-compose.yml` はホストの 5432 を固定で使うため、**複数 Worktree で同時に `docker compose up` しない。** 既に起動している DB コンテナを共有するか、ユーザーに確認する。`docker compose down -v` などでボリューム（データ）を削除しない。
- 共有 DB に対するマイグレーションやデータ投入は他タスクに影響するため、実行前に報告する。
- 仮想環境（`backend/.venv`）は Worktree ごとに作成する。起動したサーバーは作業終了時に停止し、他セッションのプロセスは停止しない。
