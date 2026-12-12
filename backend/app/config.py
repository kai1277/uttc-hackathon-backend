from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """環境変数から読み込む設定。ローカルでは backend/.env を使う。"""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # DB: DATABASE_URL を直接指定するか、Cloud SQL 用の個別値を指定する
    database_url: str | None = None
    db_user: str = "postgres"
    db_pass: str = ""
    db_name: str = "furima"
    # Cloud Run では "project:region:instance" を指定すると Unix ソケット経由で接続する
    instance_connection_name: str | None = None

    # Gemini (Vertex AI)
    # location は Gemini の接続先。新しいモデルは "global" エンドポイントでのみ提供されることが多い
    # （Cloud Run/Cloud SQL のリージョンとは別物）。google-genai>=1.x が必要。
    google_cloud_project: str | None = None
    google_cloud_location: str = "global"
    gemini_model: str = "gemini-3.5-flash"
    # Gemini 1 リクエストあたりのタイムアウト（秒、0.001〜300）。SDK にはミリ秒に変換して渡す
    gemini_timeout_seconds: float = Field(default=30.0, ge=0.001, le=300)
    # M1 商品説明文の生成の最大出力トークン（GenerateContentConfig.max_output_tokens）
    ai_description_max_output_tokens: int = Field(default=2048, ge=1, le=65536)

    # AI の利用回数の上限（AI-01-L。PostgreSQL の ai_usage_events で数える。日次は UTC）
    # ユーザー単位: 直近 60 秒間・UTC の当日。サービス全体: UTC の当日（全ユーザーの合計）
    ai_rate_limit_user_per_minute: int = Field(default=5, gt=0)
    ai_rate_limit_user_per_day: int = Field(default=50, gt=0)
    ai_rate_limit_global_per_day: int = Field(default=500, gt=0)

    # Firebase Authentication（BE-02）: ID トークンの aud / iss の検証に使う。
    # 未設定なら google_cloud_project を使う（firebase_project_id_or_default）
    firebase_project_id: str | None = None

    # 商品画像（BE-03）: 非公開 GCS バケット。値は INFRA-01 が決める。未設定なら画像機能は 503
    gcs_bucket_name: str | None = None
    # 署名付き URL の署名に使うサービスアカウントのメール。
    # 未設定なら実行環境の認証情報から取得する。
    # 【暫定】要否は INFRA-01 の検証結果で確定する（docs/architecture.md §12 R1-8）
    gcs_signing_service_account: str | None = None
    # 署名付き URL の有効期限（秒、60〜3600。既定 15 分）
    image_signed_url_ttl_seconds: int = Field(default=900, ge=60, le=3600)

    # 学習済みモデルの配置先（ML-01 / ML-02）【暫定】
    ml_model_dir: str = "ml/models"

    # CORS: カンマ区切り（例: https://xxx.vercel.app,http://localhost:5173）
    cors_origins: str = "http://localhost:5173"

    @property
    def firebase_project_id_or_default(self) -> str | None:
        return self.firebase_project_id or self.google_cloud_project

    @property
    def sqlalchemy_url(self) -> str | None:
        if self.database_url:
            return self.database_url
        if self.instance_connection_name:
            return (
                f"postgresql+psycopg://{self.db_user}:{self.db_pass}@/{self.db_name}"
                f"?host=/cloudsql/{self.instance_connection_name}"
            )
        return None


@lru_cache
def get_settings() -> Settings:
    return Settings()
