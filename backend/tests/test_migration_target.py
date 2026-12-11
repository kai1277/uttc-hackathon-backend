"""Alembic が意図しない DB に接続しないこと（BE01-03）。

create_engine をモックし、実際の DB には一切接続しない。
"""

import argparse
import io
import os
import re
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import sqlalchemy
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from migrations.target import (
    LOCAL_COMPOSE_DB,
    MigrationTargetError,
    assert_not_cloud_sql,
    resolve_database_url,
    validate_local_url,
)

BACKEND = Path(__file__).resolve().parents[1]
SECRET_PW = "SYNTH-SECRET-dbpass-5150"
ENV_URL = f"postgresql+psycopg://envuser:{SECRET_PW}@db.env.example:5432/env_db"
SHELL_URL = f"postgresql+psycopg://shelluser:{SECRET_PW}@db.shell.example:5432/shell_db"


class StopBeforeConnect(Exception):
    pass


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """.env とシェル環境変数に、異なる合成 DATABASE_URL / Cloud SQL 設定を入れる。"""
    (tmp_path / ".env").write_text(
        f"DATABASE_URL={ENV_URL}\nINSTANCE_CONNECTION_NAME=proj:region:inst\nDB_PASS={SECRET_PW}\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", SHELL_URL)
    monkeypatch.setenv("INSTANCE_CONNECTION_NAME", "proj:region:inst")
    monkeypatch.setenv("DB_PASS", SECRET_PW)
    return tmp_path


@pytest.fixture
def engine_spy(monkeypatch):
    """Engine 生成を横取りし、接続前に止める。"""
    spy = MagicMock(side_effect=StopBeforeConnect)
    monkeypatch.setattr(sqlalchemy, "create_engine", spy)
    return spy


def run_alembic(*x_args: str, sql: bool = False) -> str:
    cfg = Config()  # alembic.ini のロギング設定は読まない（pytest のログ捕捉を壊さないため）
    cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    cfg.set_main_option("path_separator", "os")
    cfg.cmd_opts = argparse.Namespace(x=list(x_args))
    out = io.StringIO()
    cfg.stdout = out
    with redirect_stdout(out):
        command.upgrade(cfg, "head", sql=sql)
    return out.getvalue()


def test_local_ignores_env_file_and_shell_database_url(isolated_env, engine_spy):
    with pytest.raises(StopBeforeConnect):
        run_alembic("target=local")
    url = engine_spy.call_args.args[0]
    assert url.host == "localhost"
    assert url.port == LOCAL_COMPOSE_DB["port"]
    assert url.database == LOCAL_COMPOSE_DB["database"]
    assert url.username == LOCAL_COMPOSE_DB["user"]
    assert not url.query  # Cloud SQL の Unix ソケットにフォールバックしない
    # 実際の接続先（hostaddr）もループバックに固定する
    assert engine_spy.call_args.kwargs["connect_args"] == {"hostaddr": "127.0.0.1"}


def test_missing_target_stops_before_engine(isolated_env, engine_spy):
    with pytest.raises(SystemExit) as exc_info:
        run_alembic()
    assert "target=local" in str(exc_info.value)
    engine_spy.assert_not_called()


@pytest.mark.parametrize(
    "db_url",
    [
        f"postgresql+psycopg://postgres:{SECRET_PW}@db.prod.example:5432/furima",  # host
        f"postgresql+psycopg://postgres:{SECRET_PW}@localhost:5433/furima",  # port
        f"postgresql+psycopg://postgres:{SECRET_PW}@localhost:5432/other",  # database
        f"postgresql+psycopg://furima:{SECRET_PW}@localhost:5432/furima",  # user
        f"postgresql+psycopg://postgres:{SECRET_PW}@/furima?host=/cloudsql/p:r:i",  # socket
        f"postgresql+psycopg://postgres:{SECRET_PW}@localhost:5432/furima?host=/cloudsql/p:r:i",
        f"postgresql+psycopg://postgres:{SECRET_PW}@localhost:5432/furima?hostaddr=203.0.113.7",
        f"postgresql+psycopg://postgres:{SECRET_PW}@localhost:abc/furima",  # 不正なポート
        f"postgresql+psycopg://postgres:{SECRET_PW}@[::1:5432/furima",  # 不正な形式
        f"mysql+pymysql://postgres:{SECRET_PW}@localhost:5432/furima",  # driver
        "not a url",
    ],
)
def test_disallowed_local_url_stops_before_engine(isolated_env, engine_spy, db_url):
    with pytest.raises(SystemExit) as exc_info:
        run_alembic("target=local", f"db_url={db_url}")
    engine_spy.assert_not_called()
    assert SECRET_PW not in str(exc_info.value)
    assert "db.prod.example" not in str(exc_info.value)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_explicit_valid_local_url(isolated_env, engine_spy, host):
    with pytest.raises(StopBeforeConnect):
        run_alembic("target=local", f"db_url=postgresql+psycopg://postgres:postgres@{host}:5432/furima")
    assert engine_spy.call_args.args[0].host == host


def test_settings_target_uses_app_settings(isolated_env, engine_spy):
    with pytest.raises(StopBeforeConnect):
        run_alembic("target=settings")
    # pydantic-settings の優先順位どおり（シェル > .env）。明示的に target=settings のときだけ
    assert engine_spy.call_args.args[0].host == "db.shell.example"


def test_settings_target_without_config(tmp_path, monkeypatch, engine_spy):
    monkeypatch.chdir(tmp_path)
    for name in ("DATABASE_URL", "INSTANCE_CONNECTION_NAME"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SystemExit):
        run_alembic("target=settings")
    engine_spy.assert_not_called()


def test_offline_sql_mode_does_not_connect(isolated_env, engine_spy):
    out = run_alembic("target=local", sql=True)
    engine_spy.assert_not_called()
    assert "BEGIN;" in out and "COMMIT;" in out


def test_resolve_unit_cases():
    never = MagicMock(side_effect=AssertionError("settings must not be read"))
    assert resolve_database_url({"target": "local"}, never).host == "localhost"
    with pytest.raises(MigrationTargetError):
        resolve_database_url({"target": "prod"}, never)
    with pytest.raises(MigrationTargetError):
        resolve_database_url({"target": "settings", "db_url": "x"}, never)
    never.assert_not_called()


def test_cloud_sql_guard_after_connect():
    conn = MagicMock()
    conn.execute.return_value.first.return_value = (1,)
    with pytest.raises(MigrationTargetError):
        assert_not_cloud_sql(conn)
    conn.execute.return_value.first.return_value = None
    assert_not_cloud_sql(conn)


def test_local_settings_match_docker_compose():
    compose = (BACKEND.parent / "docker-compose.yml").read_text()

    def value(key: str) -> str:
        return re.search(rf"^\s*{key}:\s*(\S+)\s*$", compose, re.M).group(1)

    assert value("POSTGRES_USER") == LOCAL_COMPOSE_DB["user"]
    assert value("POSTGRES_PASSWORD") == LOCAL_COMPOSE_DB["password"]
    assert value("POSTGRES_DB") == LOCAL_COMPOSE_DB["database"]
    assert re.search(rf'"{LOCAL_COMPOSE_DB["port"]}:5432"', compose)
    validate_local_url(make_url(
        f"postgresql+psycopg://{value('POSTGRES_USER')}@localhost:{LOCAL_COMPOSE_DB['port']}/"
        f"{value('POSTGRES_DB')}"
    ))


def test_env_py_uses_base_metadata():
    """autogenerate の対象が app.db.Base.metadata であること（モデル登録の前提）。"""
    source = (BACKEND / "migrations" / "env.py").read_text()
    assert "import app.models" in source
    assert "target_metadata = Base.metadata" in source


def test_pghostaddr_cannot_redirect_local(isolated_env, engine_spy, monkeypatch):
    """PGHOSTADDR（libpq の環境変数）に合成リモート IP があっても、
    明示した hostaddr が優先される。"""
    monkeypatch.setenv("PGHOSTADDR", "203.0.113.7")
    monkeypatch.setenv("PGHOST", "db.remote.example")
    monkeypatch.setenv("PGPORT", "6543")
    with pytest.raises(StopBeforeConnect):
        run_alembic("target=local")
    url = engine_spy.call_args.args[0]
    assert (url.host, url.port, url.database, url.username) == (
        "localhost", 5432, "furima", "postgres"
    )
    assert engine_spy.call_args.kwargs["connect_args"] == {"hostaddr": "127.0.0.1"}


def test_ipv6_loopback_is_pinned(isolated_env, engine_spy):
    with pytest.raises(StopBeforeConnect):
        run_alembic("target=local", "db_url=postgresql+psycopg://postgres:postgres@[::1]:5432/furima")
    assert engine_spy.call_args.kwargs["connect_args"] == {"hostaddr": "::1"}


def test_malformed_settings_url_is_hidden(tmp_path, monkeypatch, engine_spy):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"postgresql+psycopg://u:{SECRET_PW}@db.example:abc/x")
    with pytest.raises(SystemExit) as exc_info:
        run_alembic("target=settings")
    engine_spy.assert_not_called()
    message = str(exc_info.value)
    assert "解釈できません" in message
    assert SECRET_PW not in message and "db.example" not in message
    assert exc_info.value.__context__ is None or exc_info.value.__suppress_context__


def test_settings_target_does_not_pin_hostaddr(isolated_env, engine_spy):
    with pytest.raises(StopBeforeConnect):
        run_alembic("target=settings")
    assert engine_spy.call_args.kwargs["connect_args"] == {}


class StopAfterRollback(Exception):
    pass


def _mock_engine(monkeypatch, events: list):
    conn = MagicMock()
    conn.rollback.side_effect = lambda: (events.append("rollback"), _raise(StopAfterRollback))
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn
    monkeypatch.setattr(sqlalchemy, "create_engine", MagicMock(return_value=engine))
    return conn


def _raise(exc):
    raise exc


def test_guard_transaction_is_rolled_back_before_alembic(isolated_env, monkeypatch):
    """BE01-R1-01: 確認用 SELECT のトランザクションを rollback してから Alembic に渡す。"""
    import migrations.target as target_module

    events: list = []
    _mock_engine(monkeypatch, events)
    monkeypatch.setattr(target_module, "assert_not_cloud_sql", lambda c: events.append("guard"))
    with pytest.raises(StopAfterRollback):
        run_alembic("target=local")
    assert events == ["guard", "rollback"]


def test_guard_failure_stops_without_migrating(isolated_env, monkeypatch):
    import migrations.target as target_module

    events: list = []
    conn = _mock_engine(monkeypatch, events)

    def guard(_):
        raise MigrationTargetError("Cloud SQL のようです")

    monkeypatch.setattr(target_module, "assert_not_cloud_sql", guard)
    with pytest.raises(SystemExit):
        run_alembic("target=local")
    conn.rollback.assert_not_called()
    conn.begin.assert_not_called()


@pytest.mark.skipif(
    not os.environ.get("MIGRATION_TEST_PG_PORT"),
    reason="使い捨て PostgreSQL がある場合のみ（MIGRATION_TEST_PG_PORT=<port>）",
)
def test_local_migration_is_persisted_on_real_postgres(tmp_path, monkeypatch):
    """使い捨ての PostgreSQL（compose とは別ポート・ボリュームなし）で、target=local の
    マイグレーションが commit され、別接続から見えることを確認する。

    LOCAL_COMPOSE_DB のポートだけを使い捨てコンテナのポートに差し替える。
    一時 revision は tmp_path に置き、最後に downgrade で元に戻す。
    """
    import migrations.target as target_module

    port = int(os.environ["MIGRATION_TEST_PG_PORT"])
    monkeypatch.setitem(target_module.LOCAL_COMPOSE_DB, "port", port)
    monkeypatch.setenv("PGHOSTADDR", "203.0.113.7")  # 固定した hostaddr が優先されること
    monkeypatch.chdir(tmp_path)
    versions = tmp_path / "versions"
    versions.mkdir()
    (versions / "tmp0001_probe.py").write_text(
        "from alembic import op\nimport sqlalchemy as sa\n\n"
        "revision = 'tmp0001'\ndown_revision = None\nbranch_labels = None\ndepends_on = None\n\n"
        "def upgrade():\n    op.create_table('tmp_migration_probe', sa.Column('id', sa.Integer,"
        " primary_key=True))\n\n"
        "def downgrade():\n    op.drop_table('tmp_migration_probe')\n"
    )

    def alembic(cmd, rev):
        cfg = Config()
        cfg.set_main_option("script_location", str(BACKEND / "migrations"))
        cfg.set_main_option("version_locations", str(versions))
        cfg.set_main_option("path_separator", "os")
        cfg.cmd_opts = argparse.Namespace(x=["target=local"])
        getattr(command, cmd)(cfg, rev)

    real_create_engine = sqlalchemy.create_engine
    url = target_module.local_compose_url("127.0.0.1")

    def inspect():
        engine = real_create_engine(url, connect_args={"hostaddr": "127.0.0.1"})
        with engine.connect() as conn:  # マイグレーションとは別の接続
            def scalar(sql):
                return conn.execute(sqlalchemy.text(sql)).scalar_one_or_none()

            table = scalar("SELECT to_regclass('public.tmp_migration_probe') IS NOT NULL")
            version = None
            if scalar("SELECT to_regclass('public.alembic_version') IS NOT NULL"):
                version = scalar("SELECT version_num FROM alembic_version")
        engine.dispose()
        return table, version

    alembic("upgrade", "head")
    try:
        assert inspect() == (True, "tmp0001")
    finally:
        alembic("downgrade", "base")
    assert inspect() == (False, None)
