"""Alembic の実行環境。

接続先は `-x target=local|settings` で必ず明示する（migrations/target.py を参照）。
alembic.ini には接続先を書かない。
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

import app.models  # noqa: F401  モデルを Base.metadata に登録する
from app.config import get_settings
from app.db import Base

# alembic.ini の prepend_sys_path = . により backend/ が sys.path にあるので import できる
from migrations.target import (
    MigrationTargetError,
    assert_not_cloud_sql,
    local_connect_args,
    resolve_database_url,
)

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata
x_args = context.get_x_argument(as_dictionary=True)

try:
    database_url = resolve_database_url(x_args, lambda: get_settings().sqlalchemy_url)
except MigrationTargetError as e:
    # URL・パスワードを含まない安全なメッセージだけを表示して終了する
    raise SystemExit(f"[alembic] {e}") from None
is_local = x_args.get("target") == "local"


def run_migrations_offline() -> None:
    """DB に接続せず SQL を出力する（alembic -x target=local upgrade head --sql）。"""
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connect_args = local_connect_args(database_url) if is_local else {}
    connectable = create_engine(database_url, poolclass=pool.NullPool, connect_args=connect_args)
    with connectable.connect() as connection:
        if is_local:
            try:
                assert_not_cloud_sql(connection)
            except MigrationTargetError as e:
                raise SystemExit(f"[alembic] {e}") from None
            # 確認用の SELECT で始まったトランザクションを終了し、Alembic 自身に
            # トランザクションを開始・commit させる（残したままだと変更が commit されない）
            connection.rollback()
        context.configure(
            connection=connection, target_metadata=target_metadata, compare_type=True
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
