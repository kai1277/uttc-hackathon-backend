"""BE-04 実 PostgreSQL 16。起動手順・使い捨て DB は test_items_postgres と共通。"""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import event, select, text

from app.dependencies import db as db_dep
from app.models import Category, Item, Transaction
from tests import test_items_postgres
from tests.items_helpers import FakeImageStorage, add_item
from tests.test_transactions import BUYER, OTHER, SELLER, error, purchase, setup_client

pg_factory = test_items_postgres.factory
pytestmark = pytest.mark.skipif(
    not os.getenv("MIGRATION_TEST_PG_PORT"), reason="専用 PostgreSQL 16 が必要"
)


@pytest.fixture
def env(monkeypatch, pg_factory):
    monkeypatch.setattr(db_dep, "get_session_factory", lambda: pg_factory)
    with pg_factory() as db:
        assert db.scalar(text("SHOW server_version")).startswith("16.")
        category = db.scalar(select(Category.id))
    client, seller = setup_client(monkeypatch, pg_factory, FakeImageStorage())
    with client:
        yield client, pg_factory, add_item(pg_factory, seller.id, category_id=category)


def race(factory, first, second):
    # 両リクエストが別接続で DB トランザクションを開始してから進める。
    barrier = Barrier(2, timeout=10)
    engine = factory.kw["bind"]

    def sync(conn):
        barrier.wait()

    event.listen(engine, "begin", sync)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(fn) for fn in (first, second)]
            return [f.result() for f in futures]
    finally:
        event.remove(engine, "begin", sync)


def check(factory, item, status, *states):
    with factory() as db:
        product = db.get(Item, item.id)
        assert product.status == status
        rows = db.scalars(select(Transaction).where(Transaction.item_id == item.id)).all()
        assert sorted(t.status for t in rows) == sorted(states)
        for tx in rows:
            if tx.status != "cancelled":
                assert tx.price == product.price


@pytest.mark.parametrize("who", [BUYER, OTHER])
def test_double_purchase(env, who):
    c, f, item = env
    a, b = race(
        f,
        lambda: c.post(purchase(item), headers=BUYER),
        lambda: c.post(purchase(item), headers=who),
    )
    win, lose = sorted((a, b), key=lambda r: r.status_code)
    assert win.status_code == 201
    error(lose, 409, "item_not_purchasable")
    check(f, item, "reserved", "purchased")


@pytest.mark.parametrize("edit", ["price", "withdraw"])
def test_edit(env, edit):
    c, f, item = env
    url = f"/api/items/{item.id}"

    def change():
        if edit == "price":
            return c.patch(url, headers=SELLER, json={"price": 4200})
        return c.delete(url, headers=SELLER)

    buy, update = race(
        f, lambda: c.post(purchase(item), headers=BUYER, json={"expected_price": 3200}), change
    )
    if buy.status_code == 201:
        error(update, 409, "item_not_editable")
        assert buy.json()["price"] == 3200
        check(f, item, "reserved", "purchased")
    elif edit == "price":
        assert update.status_code == 200
        error(buy, 409, "price_changed")
        check(f, item, "listed")
        with f() as db:
            assert db.get(Item, item.id).price == 4200
    else:
        assert update.status_code == 204
        error(buy, 404, "not_found")
        check(f, item, "withdrawn")


@pytest.mark.parametrize(
    "first,second",
    [
        ("ship", "ship"),
        ("ship", "cancel"),
        ("cancel", "cancel"),
        ("complete", "complete"),
        ("complete", "cancel"),
    ],
)
def test_transitions(env, first, second):
    c, f, item = env
    path = c.post(purchase(item), headers=BUYER).headers["Location"]

    def act(action):
        return c.post(path + "/" + action, headers=SELLER if action == "ship" else BUYER)

    if first == "complete":
        assert act("ship").status_code == 200
    results = race(f, lambda: act(first), lambda: act(second))
    win, lose = sorted(results, key=lambda r: r.status_code)
    assert win.status_code == 200
    error(lose, 409, "invalid_transaction_status")
    winner = first if results[0].status_code == 200 else second
    if first == "complete":
        assert winner == "complete"
    product, state = {
        "ship": ("reserved", "shipped"),
        "cancel": ("listed", "cancelled"),
        "complete": ("sold", "completed"),
    }[winner]
    assert win.json()["status"] == state
    check(f, item, product, state)


def test_repurchase(env):
    c, f, item = env
    old = c.post(purchase(item), headers=BUYER).headers["Location"]
    assert c.post(old + "/cancel", headers=SELLER).status_code == 200
    check(f, item, "listed", "cancelled")
    assert c.patch(f"/api/items/{item.id}", headers=SELLER, json={"price": 4200}).status_code == 200
    new = c.post(purchase(item), headers=OTHER)
    assert new.status_code == 201 and new.json()["price"] == 4200
    for action in ("cancel", "complete"):
        error(c.post(old + "/" + action, headers=BUYER), 409, "invalid_transaction_status")
    check(f, item, "reserved", "cancelled", "purchased")
    assert c.get(new.headers["Location"], headers=OTHER).json()["status"] == "purchased"


def test_insert_failure(env):
    c, f, item = env
    # 有効取引が既に存在する不整合を作り、実際の部分一意インデックスに衝突させる。
    assert c.post(purchase(item), headers=BUYER).status_code == 201
    with f() as db:
        db.get(Item, item.id).status = "listed"
        db.commit()
    error(c.post(purchase(item), headers=OTHER), 409, "item_not_purchasable")
    check(f, item, "listed", "purchased")
