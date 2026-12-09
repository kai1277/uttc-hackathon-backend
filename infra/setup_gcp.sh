#!/usr/bin/env bash
# GCP の最小構成を一度だけ作るスクリプト
#   - API 有効化 / Cloud SQL(PostgreSQL 16) / DB・ユーザー / Secret Manager / Cloud Run 用サービスアカウント
# 使い方: gcloud auth login 済みの状態で `bash infra/setup_gcp.sh`
set -euo pipefail
cd "$(dirname "$0")"
source ./env.sh

gcloud config set project "$PROJECT_ID"

echo "==> API を有効化"
gcloud services enable \
  run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  sqladmin.googleapis.com secretmanager.googleapis.com aiplatform.googleapis.com

echo "==> Cloud SQL インスタンス作成（数分かかります）"
if ! gcloud sql instances describe "$SQL_INSTANCE" >/dev/null 2>&1; then
  gcloud sql instances create "$SQL_INSTANCE" \
    --database-version=POSTGRES_16 --edition=ENTERPRISE --tier=db-f1-micro \
    --region="$REGION" --storage-size=10GB --storage-auto-increase
fi

echo "==> DB とユーザー作成"
gcloud sql databases describe "$DB_NAME" --instance="$SQL_INSTANCE" >/dev/null 2>&1 \
  || gcloud sql databases create "$DB_NAME" --instance="$SQL_INSTANCE"

if ! gcloud secrets describe db-pass >/dev/null 2>&1; then
  DB_PASS="$(openssl rand -base64 24 | tr -d '/+=')"
  gcloud sql users create "$DB_USER" --instance="$SQL_INSTANCE" --password="$DB_PASS"
  printf '%s' "$DB_PASS" | gcloud secrets create db-pass --data-file=-
fi

echo "==> Cloud Run 用サービスアカウント作成と権限付与"
SA_EMAIL="${RUN_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
gcloud iam service-accounts describe "$SA_EMAIL" >/dev/null 2>&1 \
  || gcloud iam service-accounts create "$RUN_SA_NAME" --display-name="Furima API (Cloud Run)"
for role in roles/cloudsql.client roles/aiplatform.user roles/secretmanager.secretAccessor; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:${SA_EMAIL}" --role="$role" --condition=None >/dev/null
done

echo "==> 完了。次は bash infra/deploy_backend.sh を実行してください"
