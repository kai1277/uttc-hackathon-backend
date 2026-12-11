"""DB 接続の共通基盤（Engine / Session Factory / DeclarativeBase）。

トランザクション管理方針:
- 1 リクエスト = 1 Session。Session は `app.dependencies.db.get_db` で受け取る。
- repositories は add / flush / select のみを行い、commit しない。
- services がユースケースの区切りで `db.commit()` を明示的に呼ぶ（読み取りのみなら不要）。
- 例外が発生した場合は get_db が rollback する。最後に必ず close する。
  commit されなかった変更は close 時に破棄される。
"""

from functools import lru_cache

from sqlalchemy import Engine, MetaData, create_engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

# Alembic の autogenerate で制約名が安定するよう命名規則を固定する
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """全 ORM モデルの基底クラス。モデルは app/models/ に定義する。"""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


@lru_cache
def get_engine() -> Engine | None:
    url = get_settings().sqlalchemy_url
    if not url:
        return None
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=2)


# 公開 DB ヘルスチェック専用 Engine の上限（業務用の get_engine とは別のプールを使う）
HEALTH_POOL_TIMEOUT_SECONDS = 2  # プールから接続を借りる待ち時間
HEALTH_CONNECT_TIMEOUT_SECONDS = 3  # libpq の接続確立（TCP / Unix ソケット・認証）
HEALTH_STATEMENT_TIMEOUT_MS = 2000  # サーバー側でクエリを打ち切る（statement_timeout）


@lru_cache
def get_health_engine() -> Engine | None:
    """公開 DB ヘルスチェック専用の小さな Engine。

    - 業務用プールを消費しない（ヘルスチェックへの大量アクセスで業務 API の接続が枯渇しない）。
    - 接続数は最大 2。プール待ち・接続確立・クエリの各処理に有限の上限を設ける。
      クエリの上限はサーバー側の statement_timeout なので、打ち切られた処理が DB に残らない。
    """
    url = get_settings().sqlalchemy_url
    if not url:
        return None
    connect_args: dict[str, object] = {}
    if make_url(url).get_backend_name() == "postgresql":
        connect_args = {
            "connect_timeout": HEALTH_CONNECT_TIMEOUT_SECONDS,
            "options": f"-c statement_timeout={HEALTH_STATEMENT_TIMEOUT_MS}",
        }
    return create_engine(
        url,
        pool_size=1,
        max_overflow=1,
        pool_timeout=HEALTH_POOL_TIMEOUT_SECONDS,
        pool_pre_ping=True,
        connect_args=connect_args,
    )


@lru_cache
def get_session_factory() -> sessionmaker[Session] | None:
    engine = get_engine()
    if engine is None:
        return None
    # expire_on_commit=False: commit 後に ORM オブジェクトをレスポンス用スキーマへ変換しやすくする
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
