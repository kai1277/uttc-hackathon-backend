"""認証・ユーザー API のテスト用ヘルパー。

users テーブルだけを持つインメモリ SQLite と、ID トークン検証のフェイク。

実 PostgreSQL での同時登録の検証は tests/test_users_postgres.py。
"""

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.dependencies import db as db_dep
from app.integrations import firebase
from app.models import User


def create_users_engine() -> Engine:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )

    @event.listens_for(engine, "connect")
    def _register_functions(dbapi_conn, _record) -> None:
        # users の CHECK（char_length(btrim(display_name)) > 0）を SQLite でも評価できるようにする
        dbapi_conn.create_function("char_length", 1, len)
        dbapi_conn.create_function("btrim", 1, lambda s: s.strip(" "))

    User.__table__.create(engine)
    return engine


def install_db(monkeypatch, engine: Engine) -> sessionmaker[Session]:
    """アプリの get_db がこの Engine を使うようにする（本番と同じ expire_on_commit=False）。"""
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_dep, "get_session_factory", lambda: factory)
    return factory


class FakeVerifier:
    """firebase.verify_id_token の差し替え。トークン文字列 → uid または例外。"""

    def __init__(self, tokens: dict[str, str | Exception]) -> None:
        self.tokens = tokens
        self.calls: list[str] = []

    def __call__(self, token: str) -> str:
        self.calls.append(token)
        result = self.tokens.get(token, firebase.InvalidTokenError("invalid"))
        if isinstance(result, Exception):
            raise result
        return result


def install_verifier(monkeypatch, tokens: dict[str, str | Exception]) -> FakeVerifier:
    fake = FakeVerifier(tokens)
    monkeypatch.setattr(firebase, "verify_id_token", fake)
    return fake


def add_user(factory: sessionmaker[Session], firebase_uid: str, display_name: str) -> User:
    with factory() as db:
        user = User(firebase_uid=firebase_uid, display_name=display_name)
        db.add(user)
        db.commit()
        db.refresh(user)
        return user
