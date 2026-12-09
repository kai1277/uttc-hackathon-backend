# デフォルト値（公開リポジトリ用のプレースホルダー）
# 実際の値は infra/env.local.sh に書いてください（.gitignore 済み・コミットされません）
#   例: echo 'export PROJECT_ID="my-project"' > infra/env.local.sh
#   ※ env.sh を丸ごとコピーしないこと（自分自身を読み込み続けてしまう）
export PROJECT_ID="your-gcp-project-id"
export REGION="asia-northeast1"
export SERVICE_NAME="furima-api"
export SQL_INSTANCE="furima-db"
export DB_NAME="furima"
export DB_USER="furima"
export RUN_SA_NAME="furima-api-sa"
# Gemini (Vertex AI)。接続先は Cloud Run のリージョンとは別で、新モデルは global でのみ提供されることが多い
export GEMINI_MODEL="gemini-3.5-flash"
export GEMINI_LOCATION="global"
# Vercel のURL が決まったら入れる（カンマ区切り。*.vercel.app は正規表現で許可済み）
export CORS_ORIGINS="http://localhost:5173"

# ローカル設定で上書き
_ENV_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "$_ENV_DIR/env.local.sh" ]; then
  # shellcheck source=/dev/null
  source "$_ENV_DIR/env.local.sh"
fi
unset _ENV_DIR
