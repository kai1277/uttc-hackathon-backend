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

    # CORS: カンマ区切り（例: https://xxx.vercel.app,http://localhost:5173）
    cors_origins: str = "http://localhost:5173"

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
