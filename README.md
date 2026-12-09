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
├── backend/           # FastAPI（Dockerfile で Cloud Run にデプロイ）
│   ├── app/main.py
│   ├── app/config.py  # 環境変数による設定
│   ├── app/db.py      # Cloud SQL 接続
│   └── app/routers/health.py  # 疎通確認 API
├── ml/                # 機械学習（準備中）
├── infra/             # GCP 構築・デプロイスクリプト
├── docker-compose.yml # ローカル用 PostgreSQL
└── .github/workflows/ci.yml
```

## ローカル開発

```bash
# DB
docker compose up -d

# バックエンド
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
uvicorn app.main:app --reload --port 8080
```

## デプロイ

```bash
# GCP（初回のみ）: 環境固有の値は infra/env.local.sh に書く（.gitignore 済み）
echo 'export PROJECT_ID="<your-gcp-project-id>"' > infra/env.local.sh
gcloud auth login
bash infra/setup_gcp.sh
bash infra/deploy_backend.sh   # 表示された Cloud Run URL をフロントエンドの VITE_API_BASE_URL に設定
```
