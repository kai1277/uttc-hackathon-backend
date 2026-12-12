"""同一 uid の同時登録の実 PostgreSQL 16 での検証（DB の UNIQUE 制約で 1 件だけ作成されること）。

tests/test_migration_postgres.py と同じ使い捨て PostgreSQL
（compose とは別ポート・ボリュームなし）で実行する:

    docker run -d --rm --name furima-pg-test -p 127.0.0.1:55432:5432 \\
        -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=furima postgres:16
    MIGRATION_TEST_PG_PORT=55432 pytest -q tests/test_users_postgres.py
    docker stop furima-pg-test

テストの最初と最後に downgrade base を実行し、空の状態に戻す。
"""

import argparse
import os
import threading
from pathlib import Path

import pytest
import sqlalchemy
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.errors import ConflictError
from app.models import User
from app.services import users as users_service

pytestmark = pytest.mark.skipif(
    not os.environ.get("MIGRATION_TEST_PG_PORT"),
    reason="使い捨て PostgreSQL がある場合のみ（MIGRATION_TEST_PG_PORT=<port>）",
)

BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture
def factory(monkeypatch, tmp_path):
    import migrations.target as target_module

    port = int(os.environ["MIGRATION_TEST_PG_PORT"])
    assert port != 5432, "共有の docker compose DB（5432）は使わない"
    monkeypatch.setitem(target_module.LOCAL_COMPOSE_DB, "port", port)
    monkeypatch.chdir(tmp_path)  # backend/.env を読まない

    def alembic(cmd: str, *args) -> None:
        cfg = Config()
        cfg.set_main_option("script_location", str(BACKEND / "migrations"))
        cfg.set_main_option("path_separator", "os")
        cfg.cmd_opts = argparse.Namespace(x=["target=local"])
        getattr(command, cmd)(cfg, *args)

    url = target_module.local_compose_url("127.0.0.1")
    engine = sqlalchemy.create_engine(
        url, connect_args={"hostaddr": "127.0.0.1"}, pool_size=10, max_overflow=0
    )
    alembic("downgrade", "base")
    alembic("upgrade", "head")
    try:
        yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    finally:
        engine.dispose()
        alembic("downgrade", "base")


def test_concurrent_registration_creates_one_user(factory):
    uid = "SYNTH-UID-concurrent"
    workers = 8
    barrier = threading.Barrier(workers)
    results: list[str] = []
    lock = threading.Lock()

    def register(i: int) -> None:
        with factory() as db:
            barrier.wait()
            try:
                users_service.register(db, uid, f"user{i}")
                outcome = "created"
            except ConflictError as e:
                outcome = e.code
            except Exception as e:  # noqa: BLE001
                outcome = type(e).__name__
            # 失敗した Session も rollback 済みで使い続けられる
            db.scalar(select(func.count()).select_from(User))
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=register, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == ["created"] + ["user_already_exists"] * (workers - 1)
    with factory() as db:
        query = select(func.count()).select_from(User).where(User.firebase_uid == uid)
        assert db.scalar(query) == 1


def test_only_firebase_uid_unique_violation_becomes_409(factory):
    with factory() as db:
        with pytest.raises(IntegrityError) as info:
            users_service.register(db, "SYNTH-UID-blank", "   ")  # CHECK 違反
        assert info.value.orig.diag.constraint_name == "ck_users_display_name_not_blank"
        assert db.scalar(select(func.count()).select_from(User)) == 0
