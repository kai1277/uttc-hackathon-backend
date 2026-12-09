#!/usr/bin/env bash
# backend/ を Cloud Build でビルドし Cloud Run にデプロイする（ローカルに Docker 不要）
set -euo pipefail
cd "$(dirname "$0")"
source ./env.sh

INSTANCE_CONNECTION_NAME="$(gcloud sql instances describe "$SQL_INSTANCE" --format='value(connectionName)')"
SA_EMAIL="${RUN_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

gcloud run deploy "$SERVICE_NAME" \
  --source=../backend \
  --region="$REGION" \
  --service-account="$SA_EMAIL" \
  --allow-unauthenticated \
  --add-cloudsql-instances="$INSTANCE_CONNECTION_NAME" \
  --set-env-vars="^@^INSTANCE_CONNECTION_NAME=${INSTANCE_CONNECTION_NAME}@DB_USER=${DB_USER}@DB_NAME=${DB_NAME}@GOOGLE_CLOUD_PROJECT=${PROJECT_ID}@GOOGLE_CLOUD_LOCATION=${GEMINI_LOCATION}@GEMINI_MODEL=${GEMINI_MODEL}@CORS_ORIGINS=${CORS_ORIGINS}" \
  --set-secrets="DB_PASS=db-pass:latest" \
  --min-instances=0 --max-instances=2 --memory=512Mi

URL="$(gcloud run services describe "$SERVICE_NAME" --region="$REGION" --format='value(status.url)')"
echo
echo "==> デプロイ完了: $URL"
echo "    確認: curl $URL/health && curl $URL/health/db && curl $URL/health/gemini"
echo "    Vercel の環境変数 VITE_API_BASE_URL に $URL を設定してください"
