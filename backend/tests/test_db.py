"""DB Session 管理（get_db）とトランザクション方針のテスト。

本番・ローカルの PostgreSQL には接続せず、インメモリ SQLite で検証する。
"""

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_session_factory
from app.dependencies import db as db_dep
from app.dependencies.db import DbSession, get_db
from app.errors import ConflictError, register_exception_handlers


class SpySession(Session):
    closed_count = 0

    def close(self) -> None:
        # sessionmaker は class_ のサブクラスを作るため、属性は SpySession に直接書く
        SpySession.closed_count += 1
        super().close()


@pytest.fixture
def client(monkeypatch):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)"))
    factory = sessionmaker(bind=engine, class_=SpySession, expire_on_commit=False)
    monkeypatch.setattr(db_dep, "get_session_factory", lambda: factory)
    SpySession.closed_count = 0

    app = FastAPI()
    register_exception_handlers(app)

    def insert(db: Session, body: str) -> None:
        db.execute(text("INSERT INTO notes (body) VALUES (:body)"), {"body": body})

    @app.post("/notes")
    def create(db: DbSession) -> dict:
        insert(db, "committed")
        db.commit()
        return {"ok": True}

    @app.post("/notes/conflict")
    def create_then_fail(db: DbSession) -> dict:
        insert(db, "rolled-back")
        raise ConflictError("すでに購入されています")

    @app.post("/notes/no-commit")
    def create_without_commit(db: DbSession) -> dict:
        insert(db, "discarded")
        return {"ok": True}

    @app.get("/notes")
    def list_notes(db: DbSession) -> list[str]:
        return list(db.execute(text("SELECT body FROM notes ORDER BY id")).scalars())

    yield TestClient(app)
    engine.dispose()


def test_commit_persists_and_session_is_closed(client):
    assert client.post("/notes").status_code == 200
    assert client.get("/notes").json() == ["committed"]
    assert SpySession.closed_count == 2


def test_exception_rolls_back_and_returns_common_error(client):
    res = client.post("/notes/conflict")
    assert res.status_code == 409
    assert res.json() == {
        "error": {"code": "conflict", "message": "すでに購入されています", "details": None}
    }
    assert client.get("/notes").json() == []
    assert SpySession.closed_count == 2


def test_uncommitted_changes_are_discarded(client):
    assert client.post("/notes/no-commit").status_code == 200
    assert client.get("/notes").json() == []


def test_get_db_rolls_back_and_closes_on_exception(monkeypatch):
    session = MagicMock()
    monkeypatch.setattr(db_dep, "get_session_factory", lambda: lambda: session)

    gen = get_db()
    assert next(gen) is session
    with pytest.raises(ValueError):
        gen.throw(ValueError("boom"))
    session.rollback.assert_called_once()
    session.close.assert_called_once()


def test_get_db_closes_without_rollback_on_success(monkeypatch):
    session = MagicMock()
    monkeypatch.setattr(db_dep, "get_session_factory", lambda: lambda: session)

    gen = get_db()
    next(gen)
    with pytest.raises(StopIteration):
        next(gen)
    session.rollback.assert_not_called()
    session.close.assert_called_once()


def test_db_not_configured_returns_503(monkeypatch):
    monkeypatch.setattr(db_dep, "get_session_factory", lambda: None)
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/needs-db")
    def needs_db(db: DbSession) -> dict:
        return {}

    res = TestClient(app).get("/needs-db")
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "database_unavailable"


def test_session_factory_is_none_without_database_settings(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("INSTANCE_CONNECTION_NAME", raising=False)
    monkeypatch.chdir("/")  # backend/.env を読ませない
    assert get_session_factory() is None


def test_session_factory_uses_database_url(monkeypatch):
    # Engine の生成のみで、実際には接続しない
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@localhost:1/testdb")
    factory = get_session_factory()
    assert factory is not None
    assert factory.kw["bind"].url.database == "testdb"
    assert factory.kw["expire_on_commit"] is False
    assert get_session_factory() is factory  # 1 プロセス 1 つを使い回す


def test_metadata_has_naming_convention():
    assert Base.metadata.naming_convention["pk"] == "pk_%(table_name)s"
