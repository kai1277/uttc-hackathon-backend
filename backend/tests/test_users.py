"""ユーザー API（U1〜U4）の検証。DB はインメモリ SQLite、ID トークンの検証はフェイク。

実 PostgreSQL での同時登録の検証は tests/test_users_postgres.py。
"""

from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.main import create_app
from app.models import User
from app.services import users as users_service
from tests.sqlite_users import add_user, create_users_engine, install_db, install_verifier

ALICE_UID = "SYNTH-UID-alice-0001"
BOB_UID = "SYNTH-UID-bob-0002"
NEW_UID = "SYNTH-UID-new-0003"
TOKENS = {"tok-alice": ALICE_UID, "tok-bob": BOB_UID, "tok-new": NEW_UID}
ME_KEYS = {"id", "display_name", "created_at", "updated_at"}
PUBLIC_KEYS = {"id", "display_name", "created_at"}


@pytest.fixture
def env(monkeypatch):
    engine = create_users_engine()
    factory = install_db(monkeypatch, engine)
    alice = add_user(factory, ALICE_UID, "ありす")
    bob = add_user(factory, BOB_UID, "ぼぶ")
    install_verifier(monkeypatch, TOKENS)
    yield TestClient(create_app()), factory, alice, bob
    engine.dispose()


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def assert_no_secret(res) -> None:
    for uid in (ALICE_UID, BOB_UID, NEW_UID):
        assert uid not in res.text
    assert "firebase_uid" not in res.text


def count_users(factory, uid: str) -> int:
    with factory() as db:
        return db.scalar(select(func.count()).select_from(User).where(User.firebase_uid == uid))


# ---------------------------------------------------------------- U1 POST /api/users


def test_register(env):
    client, factory, _, _ = env
    res = client.post("/api/users", json={"display_name": "　 はなこ\t"}, headers=bearer("tok-new"))
    assert res.status_code == 201
    assert res.headers["location"] == "/api/me"
    body = res.json()
    assert set(body) == ME_KEYS
    assert body["display_name"] == "はなこ"  # 前後の空白（全角・タブを含む）を除去
    assert body["created_at"].endswith("Z") and body["updated_at"].endswith("Z")
    assert_no_secret(res)
    with factory() as db:
        user = db.scalars(select(User).where(User.firebase_uid == NEW_UID)).one()
        assert str(user.id) == body["id"]


def test_register_uses_only_verified_uid(env):
    """ボディで firebase_uid / id を送っても受け付けない（422）。"""
    client, factory, alice, _ = env
    for extra in ({"firebase_uid": ALICE_UID}, {"id": str(alice.id)}):
        res = client.post(
            "/api/users", json={"display_name": "x", **extra}, headers=bearer("tok-new")
        )
        assert res.status_code == 422
        assert res.json()["error"]["details"][0]["type"] == "extra_forbidden"
    assert count_users(factory, NEW_UID) == 0


def test_register_duplicate_is_409(env):
    client, factory, _, _ = env
    res = client.post("/api/users", json={"display_name": "again"}, headers=bearer("tok-alice"))
    assert res.status_code == 409
    assert res.json()["error"] == {
        "code": "user_already_exists",
        "message": "このアカウントは既に登録されています",
        "details": None,
    }
    assert count_users(factory, ALICE_UID) == 1


def test_register_twice_in_a_row(env):
    client, factory, _, _ = env
    first = client.post("/api/users", json={"display_name": "a"}, headers=bearer("tok-new"))
    second = client.post("/api/users", json={"display_name": "b"}, headers=bearer("tok-new"))
    assert (first.status_code, second.status_code) == (201, 409)
    assert count_users(factory, NEW_UID) == 1


def test_register_requires_token(env):
    client, _, _, _ = env
    res = client.post("/api/users", json={"display_name": "x"})
    assert res.status_code == 401
    assert res.headers["www-authenticate"] == 'Bearer realm="api"'


def test_register_auth_is_checked_before_body(env):
    client, _, _, _ = env
    assert client.post("/api/users", json={}).status_code == 401


@pytest.mark.parametrize(
    ("payload", "error_type"),
    [
        ({}, "missing"),
        ({"display_name": ""}, "string_too_short"),
        ({"display_name": " 　\t "}, "string_too_short"),
        ({"display_name": "あ" * 51}, "string_too_long"),
        ({"display_name": None}, "string_type"),
        ({"display_name": 123}, "string_type"),
    ],
)
def test_register_validation(env, payload, error_type):
    client, factory, _, _ = env
    res = client.post("/api/users", json=payload, headers=bearer("tok-new"))
    assert res.status_code == 422
    detail = res.json()["error"]["details"][0]
    assert detail["type"] == error_type
    assert detail["loc"] == ["body", "display_name"]
    assert count_users(factory, NEW_UID) == 0


def test_register_accepts_50_chars(env):
    client, _, _, _ = env
    res = client.post("/api/users", json={"display_name": "あ" * 50}, headers=bearer("tok-new"))
    assert res.status_code == 201


def test_other_integrity_errors_are_not_converted_to_409(env):
    """firebase_uid の UNIQUE 違反以外（ここでは CHECK 違反）は user_already_exists にしない。"""
    _, factory, _, _ = env
    with factory() as db:
        with pytest.raises(IntegrityError):
            users_service.register(db, NEW_UID, "   ")
        # rollback 済みで Session を使い続けられる
        assert db.scalar(select(func.count()).select_from(User)) == 2


# ---------------------------------------------------------------- U2 / U3 /api/me


def test_get_me(env):
    client, _, alice, _ = env
    res = client.get("/api/me", headers=bearer("tok-alice"))
    assert res.status_code == 200
    body = res.json()
    assert set(body) == ME_KEYS
    assert body["id"] == str(alice.id)
    assert body["display_name"] == "ありす"
    assert_no_secret(res)


def test_get_me_unregistered_is_403(env):
    client, _, _, _ = env
    res = client.get("/api/me", headers=bearer("tok-new"))
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "user_not_registered"


def test_get_me_requires_token(env):
    client, _, _, _ = env
    assert client.get("/api/me").status_code == 401


def test_update_me(env):
    client, factory, alice, bob = env
    res = client.patch("/api/me", json={"display_name": "  ありす2 "}, headers=bearer("tok-alice"))
    assert res.status_code == 200
    body = res.json()
    assert set(body) == ME_KEYS
    assert body["id"] == str(alice.id)
    assert body["display_name"] == "ありす2"
    assert_no_secret(res)
    with factory() as db:
        assert db.get(User, alice.id).display_name == "ありす2"
        assert db.get(User, alice.id).firebase_uid == ALICE_UID
        assert db.get(User, bob.id).display_name == "ぼぶ"  # 他人は変わらない
    assert client.get("/api/me", headers=bearer("tok-alice")).json()["display_name"] == "ありす2"


def test_update_me_empty_body_changes_nothing(env):
    client, _, _, _ = env
    before = client.get("/api/me", headers=bearer("tok-alice")).json()
    res = client.patch("/api/me", json={}, headers=bearer("tok-alice"))
    assert res.status_code == 200
    assert res.json() == before


@pytest.mark.parametrize(
    ("payload", "error_type"),
    [
        ({"display_name": None}, "string_type"),
        ({"display_name": ""}, "string_too_short"),
        ({"display_name": "　"}, "string_too_short"),
        ({"display_name": "x" * 51}, "string_too_long"),
        ({"id": str(uuid4())}, "extra_forbidden"),
        ({"firebase_uid": BOB_UID}, "extra_forbidden"),
        ({"created_at": "2026-01-01T00:00:00Z"}, "extra_forbidden"),
    ],
)
def test_update_me_validation(env, payload, error_type):
    client, factory, alice, _ = env
    res = client.patch("/api/me", json=payload, headers=bearer("tok-alice"))
    assert res.status_code == 422
    assert res.json()["error"]["details"][0]["type"] == error_type
    with factory() as db:
        user = db.get(User, alice.id)
        assert (user.display_name, user.firebase_uid) == ("ありす", ALICE_UID)


def test_update_me_unregistered_is_403(env):
    client, _, _, _ = env
    res = client.patch("/api/me", json={"display_name": "x"}, headers=bearer("tok-new"))
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "user_not_registered"


def test_update_me_requires_token(env):
    client, _, _, _ = env
    res = client.patch("/api/me", json={"display_name": "x"})
    assert res.status_code == 401


# ---------------------------------------------------------------- U4 GET /api/users/{user_id}


def test_get_public_profile(env):
    client, _, alice, _ = env
    res = client.get(f"/api/users/{alice.id}")
    assert res.status_code == 200
    body = res.json()
    assert set(body) == PUBLIC_KEYS
    assert body["id"] == str(alice.id)
    assert body["display_name"] == "ありす"
    assert body["created_at"].endswith("Z")
    assert_no_secret(res)


def test_get_public_profile_ignores_authorization(env):
    client, _, alice, _ = env
    res = client.get(f"/api/users/{alice.id}", headers=bearer("garbage"))
    assert res.status_code == 200


def test_get_public_profile_not_found(env):
    client, _, _, _ = env
    res = client.get(f"/api/users/{uuid4()}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "not_found"


def test_get_public_profile_invalid_uuid(env):
    client, _, _, _ = env
    res = client.get("/api/users/not-a-uuid")
    assert res.status_code == 422
    assert res.json()["error"]["details"][0]["type"] == "uuid_parsing"


# ---------------------------------------------------------------- 契約（docs/openapi.yaml）との照合

OPENAPI_YAML = Path(__file__).resolve().parents[2] / "docs" / "openapi.yaml"
USER_OPERATIONS = [
    ("/api/users", "post"),
    ("/api/me", "get"),
    ("/api/me", "patch"),
    ("/api/users/{user_id}", "get"),
]


def _contract() -> dict:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load(OPENAPI_YAML.read_text(encoding="utf-8"))


@pytest.mark.parametrize(("path", "method"), USER_OPERATIONS)
def test_operations_match_contract(path, method):
    expected = _contract()["paths"][path][method]
    actual = create_app().openapi()["paths"][path][method]
    assert actual["operationId"] == expected["operationId"]
    assert set(actual["responses"]) == set(expected["responses"])
    # x-auth: none は security なし、それ以外は firebaseBearer
    assert bool(actual.get("security")) == bool(expected["security"])
    if expected["security"]:
        assert actual["security"] == [{"firebaseBearer": []}]


@pytest.mark.parametrize("name", ["UserCreate", "UserUpdate", "UserMe", "UserPublic"])
def test_schemas_match_contract(name):
    expected = _contract()["components"]["schemas"][name]
    actual = create_app().openapi()["components"]["schemas"][name]
    assert set(actual["properties"]) == set(expected["properties"])
    assert set(actual.get("required", [])) == set(expected.get("required", []))
    assert actual.get("additionalProperties") == expected.get("additionalProperties")
    for prop, spec in expected["properties"].items():
        for key in ("type", "format", "minLength", "maxLength"):
            assert actual["properties"][prop].get(key) == spec.get(key), (prop, key)
