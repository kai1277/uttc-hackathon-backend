from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.integrations.storage import get_image_storage
from app.main import create_app
from app.models import Item, Transaction
from tests.items_helpers import FakeImageStorage, add_item, add_user, create_engine_with_tables
from tests.sqlite_users import install_db, install_verifier

BASE = "/api/transactions"
BUYER = {"Authorization": "Bearer buyer"}
SELLER = {"Authorization": "Bearer seller"}
OTHER = {"Authorization": "Bearer other"}


def setup_client(monkeypatch, factory, storage):
    tokens = {name: f"private-{name}" for name in ["buyer", "seller", "other", "new"]}
    install_verifier(monkeypatch, tokens)
    users = {name: add_user(factory, uid, name) for name, uid in tokens.items() if name != "new"}
    app = create_app()
    app.dependency_overrides[get_image_storage] = lambda: storage
    return TestClient(app, raise_server_exceptions=False), users["seller"]


@pytest.fixture
def env(monkeypatch):
    factory = install_db(monkeypatch, create_engine_with_tables())
    storage = FakeImageStorage()
    client, seller = setup_client(monkeypatch, factory, storage)
    with client:
        yield client, factory, storage, add_item(factory, seller.id)


def purchase(item):
    return f"/api/items/{item.id}/purchase"


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


def test_access(env):
    c, _, storage, item = env
    path = c.post(purchase(item), headers=BUYER).headers["Location"]
    storage.signed.clear()
    for method, url in [
        (c.post, purchase(item)),
        (c.get, BASE),
        (c.get, path),
        *((c.post, path + "/" + a) for a in ("ship", "complete", "cancel")),
    ]:
        assert method(url).status_code == 401
        error(method(url, headers={"Authorization": "Bearer new"}), 403, "user_not_registered")
        if url.startswith(path):
            error(method(url, headers=OTHER), 404, "not_found")
            error(method(url.replace(path, f"{BASE}/{uuid4()}"), headers=BUYER), 404, "not_found")
    assert not storage.signed


def test_purchase(env):
    c, f, _, item = env
    url = purchase(item)
    for body in [{"expected_price": v} for v in (None, True, 1.5, "3200", 0, 10000000)] + [
        {"price": 1}
    ]:
        assert c.post(url, headers=BUYER, json=body).status_code == 422
    error(c.post(f"/api/items/{uuid4()}/purchase", headers=BUYER), 404, "not_found")
    error(c.post(url, headers=SELLER), 403, "cannot_purchase_own_item")
    error(c.post(url, headers=BUYER, json={"expected_price": 1}), 409, "price_changed")
    with f() as db:
        assert db.get(Item, item.id).status == "listed"
        assert db.scalar(select(Transaction)) is None
    r = c.post(url, headers=BUYER, json={"expected_price": 3200})
    assert r.status_code == 201, r.text
    tx = r.json()
    assert r.headers["Location"] == f"{BASE}/{tx['id']}"
    assert tx["my_role"] == "buyer" and tx["price"] == 3200 and tx["status"] == "purchased"
    assert "private-" not in r.text and "firebase_uid" not in r.text
    error(c.post(url, headers=SELLER), 403, "cannot_purchase_own_item")
    error(c.post(url, headers=OTHER, json={"expected_price": 1}), 409, "item_not_purchasable")


def test_lifecycle(env):
    c, f, _, item = env
    path = c.post(purchase(item), headers=BUYER).headers["Location"]
    assert c.get(path, headers=SELLER).json()["my_role"] == "seller"
    error(c.post(path + "/ship", headers=BUYER), 403, "forbidden")
    error(c.post(path + "/complete", headers=SELLER), 403, "forbidden")
    error(c.post(path + "/complete", headers=BUYER), 409, "invalid_transaction_status")
    shipped = c.post(path + "/ship", headers=SELLER).json()
    assert shipped["status"] == "shipped" and shipped["shipped_at"] == shipped["updated_at"]
    error(c.post(path + "/cancel", headers=SELLER), 409, "invalid_transaction_status")
    done = c.post(path + "/complete", headers=BUYER).json()
    assert done["status"] == "completed" and done["completed_at"] == done["updated_at"]
    assert done["shipped_at"] == shipped["shipped_at"]
    error(c.post(purchase(item), headers=BUYER), 409, "item_not_purchasable")
    with f() as db:
        assert db.get(Item, item.id).status == "sold"


def test_history(env):
    c, f, storage, item = env
    old = c.post(purchase(item), headers=BUYER, json={}).headers["Location"]
    assert c.post(old + "/cancel", headers=SELLER).json()["cancelled_at"]
    new = c.post(purchase(item), headers=BUYER).headers["Location"]
    for action, who in [("ship", SELLER), ("cancel", BUYER), ("complete", BUYER)]:
        error(c.post(old + "/" + action, headers=who), 409, "invalid_transaction_status")
    assert c.get(new, headers=BUYER).json()["status"] == "purchased"

    def page(who=BUYER, **params):
        r = c.get(BASE, headers=who, params=params)
        assert r.status_code == 200
        return r.json()

    assert page(role="buyer", item_id=item.id)["total"] == 2
    assert page(role="seller")["total"] == 0
    assert page(SELLER, role="seller", status="cancelled", item_id=item.id)["total"] == 1
    assert page(OTHER, item_id=item.id)["total"] == page(item_id=uuid4())["total"] == 0
    rows = page()["items"]
    assert rows == sorted(rows, key=lambda t: (t["created_at"], t["id"]), reverse=True)
    assert page(limit=1, offset=1) == dict(items=rows[1:], total=2, limit=1, offset=1)
    for query in ("role=none", "limit=101", "offset=-1", "status=sold", "item_id=1"):
        assert c.get(BASE + "?" + query, headers=BUYER).status_code == 422
    assert c.post(new + "/cancel", headers=BUYER).status_code == 200
    assert c.delete(f"/api/items/{item.id}", headers=SELLER).status_code == 204
    for who in (BUYER, SELLER):
        error(c.post(purchase(item), headers=who), 404, "not_found")
    storage.signed.clear()
    assert all(t["item"]["thumbnail_url"] is None for t in page()["items"])
    assert c.get(old, headers=BUYER).json()["item"]["thumbnail_url"] is None
    assert not storage.signed
    assert c.get(old, headers=SELLER).json()["item"]["thumbnail_url"]


def test_rollback(env):
    c, f, storage, item = env
    storage.fail_sign = True
    assert c.post(purchase(item), headers=BUYER).status_code == 503
    storage.fail_sign = False
    path = c.post(purchase(item), headers=BUYER).headers["Location"]
    storage.fail_sign = True
    assert c.post(path + "/cancel", headers=BUYER).status_code == 503
    with f() as db:
        assert db.get(Item, item.id).status == "reserved"
        db.get(Item, item.id).status = "listed"
        db.commit()
    storage.fail_sign = False
    assert c.post(path + "/cancel", headers=BUYER).status_code == 500
    with f() as db:
        assert db.get(Transaction, UUID(path.split("/")[-1])).status == "purchased"
