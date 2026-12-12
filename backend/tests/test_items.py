"""商品 API（I1〜I6・U5）の検証。DB はインメモリ SQLite、認証・GCS はフェイク。

行ロック・同時実行は tests/test_items_postgres.py（実 PostgreSQL 16）。
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.integrations.storage import get_image_storage
from app.main import create_app
from app.models import ImageUpload, Item, ItemImage, User
from tests.items_helpers import (
    CATEGORY_A,
    CATEGORY_B,
    SIGNED_PREFIX,
    FakeImageStorage,
    add_item,
    add_upload,
    add_user,
    create_engine_with_tables,
)
from tests.sqlite_users import install_db, install_verifier

TOKENS = {"tok-alice": "SYNTH-UID-alice", "tok-bob": "SYNTH-UID-bob", "tok-new": "SYNTH-UID-new"}
ALICE = {"Authorization": "Bearer tok-alice"}
BOB = {"Authorization": "Bearer tok-bob"}
SUMMARY_KEYS = {
    "id",
    "name",
    "price",
    "condition",
    "status",
    "category_id",
    "seller_id",
    "thumbnail_url",
    "created_at",
}
DETAIL_KEYS = {
    "id",
    "name",
    "description",
    "brand",
    "condition",
    "price",
    "status",
    "category",
    "seller",
    "images",
    "created_at",
    "updated_at",
}


@dataclass
class Env:
    client: TestClient
    factory: sessionmaker[Session]
    storage: FakeImageStorage
    alice: User
    bob: User


@pytest.fixture
def env(monkeypatch):
    engine = create_engine_with_tables()
    factory = install_db(monkeypatch, engine)
    install_verifier(monkeypatch, TOKENS)
    storage = FakeImageStorage()
    app = create_app()
    app.dependency_overrides[get_image_storage] = lambda: storage
    alice = add_user(factory, TOKENS["tok-alice"], "ありす")
    bob = add_user(factory, TOKENS["tok-bob"], "ぼぶ")
    with TestClient(app, raise_server_exceptions=False) as client:
        yield Env(client, factory, storage, alice, bob)


def _count(factory, model, *where) -> int:
    with factory() as db:
        return db.scalar(select(func.count()).select_from(model).where(*where))


def _item(factory, item_id) -> Item:
    with factory() as db:
        return db.get(Item, item_id)


def _create_body(ids, **overrides):
    body = {
        "name": "白スニーカー 26cm",
        "description": "数回着用しました。箱なし。",
        "brand": None,
        "condition": "good",
        "price": 3200,
        "category_id": str(CATEGORY_A),
        "image_ids": [str(i) for i in ids],
    }
    body.update(overrides)
    return body


def _error(res, status: int, code: str) -> None:
    assert res.status_code == status, res.text
    assert res.json()["error"]["code"] == code


# ====================================================================== I6 categories


def test_categories_sorted_without_auth(env):
    res = env.client.get("/api/categories", headers={"Authorization": "Basic broken"})
    assert res.status_code == 200
    assert res.json() == {
        "items": [
            {"id": str(CATEGORY_A), "name": "レディース", "sort_order": 10},
            {"id": str(CATEGORY_B), "name": "メンズ", "sort_order": 20},
        ]
    }


# ====================================================================== I1 search


def test_search_returns_only_listed_items(env):
    listed = add_item(env.factory, env.alice.id, name="listed")
    for status in ("reserved", "sold", "withdrawn"):
        add_item(env.factory, env.alice.id, name=status, status=status)
    # 認証不要の API は不正な Authorization ヘッダーを無視する
    res = env.client.get("/api/items", headers={"Authorization": "Bearer invalid"})
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 1 and body["limit"] == 20 and body["offset"] == 0
    [summary] = body["items"]
    assert set(summary) == SUMMARY_KEYS
    assert summary["id"] == str(listed.id)
    assert summary["seller_id"] == str(env.alice.id)
    assert summary["thumbnail_url"].startswith(SIGNED_PREFIX)
    assert summary["created_at"].endswith("Z")


def test_search_thumbnail_is_first_image(env):
    item = add_item(env.factory, env.alice.id, images=3)
    with env.factory() as db:
        first = db.scalar(
            select(ItemImage).where(ItemImage.item_id == item.id, ItemImage.sort_order == 0)
        )
    [summary] = env.client.get("/api/items").json()["items"]
    assert summary["thumbnail_url"].startswith(f"{SIGNED_PREFIX}{first.storage_key}?")
    assert env.storage.signed == [first.storage_key]  # サムネイルの分だけ署名する


def test_search_keywords_and_escape(env):
    a = add_item(env.factory, env.alice.id, name="Nike スニーカー", description="白", brand=None)
    b = add_item(env.factory, env.alice.id, name="サンダル", description="nike の白", brand="X")
    c = add_item(env.factory, env.alice.id, name="帽子", description="黒", brand="NIKE")
    pct = add_item(env.factory, env.alice.id, name="100% コットン", description="説明")
    add_item(env.factory, env.alice.id, name="1000 コットン", description="説明")

    def ids(**params):
        return {i["id"] for i in env.client.get("/api/items", params=params).json()["items"]}

    assert ids(q="nike") == {str(a.id), str(b.id), str(c.id)}  # 大文字小文字無視・3 列
    assert ids(q="nike　白") == {str(a.id), str(b.id)}  # 全角スペース区切りの AND
    assert ids(q="100%") == {str(pct.id)}  # % はエスケープ
    assert ids(q="_") == set()  # _ もエスケープ（任意の 1 文字にならない）


@pytest.mark.parametrize(
    "params",
    [
        {"q": "a b c d e f"},  # 6 語
        {"q": "   "},
        {"q": ""},
        {"q": "x" * 101},
        {"min_price": "0"},
        {"min_price": "1.0"},
        {"max_price": "10000000"},
        {"min_price": "500", "max_price": "100"},
        {"condition": "broken"},
        {"sort": "popular"},
        {"category_id": "not-a-uuid"},
        {"limit": "0"},
        {"limit": "101"},
        {"offset": "-1"},
        {"offset": "10001"},
    ],
)
def test_search_rejects_invalid_query(env, params):
    res = env.client.get("/api/items", params=params)
    _error(res, 422, "validation_error")
    for detail in res.json()["error"]["details"]:
        assert detail["loc"][0] == "query"
        assert "input" not in detail


def test_search_filters(env):
    cheap = add_item(env.factory, env.alice.id, price=500, condition="new")
    mid = add_item(env.factory, env.alice.id, price=1500, category_id=CATEGORY_B)
    add_item(env.factory, env.alice.id, price=9000, condition="poor")

    def ids(**params):
        return [i["id"] for i in env.client.get("/api/items", params=params).json()["items"]]

    assert ids(min_price=500, max_price=1500, sort="price_asc") == [str(cheap.id), str(mid.id)]
    assert ids(category_id=str(CATEGORY_B)) == [str(mid.id)]
    assert ids(category_id=str(uuid.uuid4())) == []  # 存在しないカテゴリは空
    assert ids(condition="new") == [str(cheap.id)]


def test_search_sort_and_pagination(env):
    base = datetime(2026, 12, 1, tzinfo=UTC)
    created = [
        add_item(env.factory, env.alice.id, price=p, created_at=base + timedelta(minutes=i))
        for i, p in enumerate([300, 100, 300, 200])
    ]

    def ids(**params):
        return [i["id"] for i in env.client.get("/api/items", params=params).json()["items"]]

    newest = [str(i.id) for i in reversed(created)]
    assert ids() == newest
    # 同じ価格は created_at 降順
    assert ids(sort="price_asc") == [str(created[i].id) for i in (1, 3, 2, 0)]
    assert ids(sort="price_desc") == [str(created[i].id) for i in (2, 0, 3, 1)]
    page = env.client.get("/api/items", params={"limit": 2, "offset": 1}).json()
    assert [i["id"] for i in page["items"]] == newest[1:3]
    assert (page["total"], page["limit"], page["offset"]) == (4, 2, 1)
    empty = env.client.get("/api/items", params={"offset": 4}).json()
    assert empty["items"] == [] and empty["total"] == 4


def test_search_skips_item_without_images(env):
    broken = add_item(env.factory, env.alice.id, images=0)  # 不変条件に反する直接投入データ
    ok = add_item(env.factory, env.alice.id)
    res = env.client.get("/api/items")
    assert res.status_code == 200
    assert [i["id"] for i in res.json()["items"]] == [str(ok.id)]
    assert str(broken.id) not in res.text


def test_search_storage_failure_is_safe_503(env):
    add_item(env.factory, env.alice.id)
    env.storage.fail_sign = True
    _error(env.client.get("/api/items"), 503, "storage_unavailable")


def test_search_without_results_does_not_touch_storage(env):
    env.storage.fail_sign = True
    assert env.client.get("/api/items").json()["items"] == []


# ====================================================================== I2 detail


def test_detail_of_listed_item_for_anonymous(env):
    item = add_item(env.factory, env.alice.id, images=3, brand="NIKE")
    res = env.client.get(f"/api/items/{item.id}")
    assert res.status_code == 200
    body = res.json()
    assert set(body) == DETAIL_KEYS
    assert body["seller"] == {
        "id": str(env.alice.id),
        "display_name": "ありす",
        "created_at": body["seller"]["created_at"],
    }
    assert body["category"] == {"id": str(CATEGORY_A), "name": "レディース", "sort_order": 10}
    assert [i["sort_order"] for i in body["images"]] == [0, 1, 2]
    assert all(set(i) == {"id", "url", "sort_order"} for i in body["images"])
    assert all(i["url"].startswith(SIGNED_PREFIX) for i in body["images"])


@pytest.mark.parametrize("status", ["reserved", "sold"])
def test_detail_of_reserved_or_sold_is_public(env, status):
    item = add_item(env.factory, env.alice.id, status=status)
    assert env.client.get(f"/api/items/{item.id}").json()["status"] == status


def test_withdrawn_detail_only_for_seller_and_not_signed_for_others(env):
    item = add_item(env.factory, env.alice.id, status="withdrawn")
    _error(env.client.get(f"/api/items/{item.id}"), 404, "not_found")
    _error(env.client.get(f"/api/items/{item.id}", headers=BOB), 404, "not_found")
    assert env.storage.signed == []  # 閲覧権限がなければ署名しない
    res = env.client.get(f"/api/items/{item.id}", headers=ALICE)
    assert res.status_code == 200 and res.json()["status"] == "withdrawn"


def test_detail_errors(env):
    _error(env.client.get(f"/api/items/{uuid.uuid4()}"), 404, "not_found")
    _error(env.client.get("/api/items/not-a-uuid"), 422, "validation_error")
    item = add_item(env.factory, env.alice.id)
    res = env.client.get(f"/api/items/{item.id}", headers={"Authorization": "Bearer bad"})
    _error(res, 401, "unauthorized")
    res = env.client.get(f"/api/items/{item.id}", headers={"Authorization": "Bearer tok-new"})
    _error(res, 403, "user_not_registered")


# ====================================================================== I3 create


def test_create_item(env):
    uploads = [add_upload(env.factory, env.alice.id) for _ in range(3)]
    order = [uploads[2], uploads[0], uploads[1]]
    body = _create_body([u.id for u in order], brand="  NIKE  ", name="　白スニーカー\t")
    res = env.client.post("/api/items", json=body, headers=ALICE)
    assert res.status_code == 201, res.text
    detail = res.json()
    assert res.headers["location"] == f"/api/items/{detail['id']}"
    assert set(detail) == DETAIL_KEYS
    assert detail["status"] == "listed"
    assert detail["name"] == "白スニーカー" and detail["brand"] == "NIKE"
    assert detail["seller"]["id"] == str(env.alice.id)
    # 表示順は image_ids の順
    keys = [i["url"].removeprefix(SIGNED_PREFIX).split("?")[0] for i in detail["images"]]
    assert keys == [u.storage_key for u in order]
    assert [i["sort_order"] for i in detail["images"]] == [0, 1, 2]
    # 未紐付け画像は消費される
    assert _count(env.factory, ImageUpload) == 0
    assert _count(env.factory, ItemImage) == 3
    assert _item(env.factory, uuid.UUID(detail["id"])).seller_id == env.alice.id


def test_create_requires_registered_user(env):
    body = _create_body([uuid.uuid4()])
    _error(env.client.post("/api/items", json=body), 401, "unauthorized")
    res = env.client.post("/api/items", json=body, headers={"Authorization": "Bearer tok-new"})
    _error(res, 403, "user_not_registered")


@pytest.mark.parametrize("case", ["other_user", "expired", "missing", "mixed"])
def test_create_with_invalid_images_rolls_back(env, case):
    mine = add_upload(env.factory, env.alice.id)
    ids = {
        "other_user": [add_upload(env.factory, env.bob.id).id],
        "expired": [add_upload(env.factory, env.alice.id, created_ago=timedelta(hours=25)).id],
        "missing": [uuid.uuid4()],
        "mixed": [mine.id, add_upload(env.factory, env.bob.id).id],
    }[case]
    before = _count(env.factory, ImageUpload)
    res = env.client.post("/api/items", json=_create_body(ids), headers=ALICE)
    _error(res, 400, "invalid_image")
    assert res.json()["error"]["details"] is None
    # 商品も画像の紐付けも作られず、未紐付け画像は残る（rollback）
    assert _count(env.factory, Item) == 0
    assert _count(env.factory, ItemImage) == 0
    assert _count(env.factory, ImageUpload) == before


def test_create_cannot_reuse_image(env):
    upload = add_upload(env.factory, env.alice.id)
    assert (
        env.client.post("/api/items", json=_create_body([upload.id]), headers=ALICE).status_code
        == 201
    )
    res = env.client.post("/api/items", json=_create_body([upload.id]), headers=ALICE)
    _error(res, 400, "invalid_image")
    assert _count(env.factory, Item) == 1


def test_create_with_unknown_category(env):
    upload = add_upload(env.factory, env.alice.id)
    body = _create_body([upload.id], category_id=str(uuid.uuid4()))
    _error(env.client.post("/api/items", json=body, headers=ALICE), 400, "invalid_category")
    assert _count(env.factory, ImageUpload) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"price": 0},
        {"price": 10_000_000},
        {"price": "3200"},
        {"price": 3200.0},
        {"price": True},
        {"name": "   "},
        {"name": "x" * 101},
        {"description": "　\t"},
        {"brand": "x" * 101},
        {"condition": "broken"},
        {"status": "sold"},
        {"seller_id": "8d0e7a52-1f7c-4a0b-9f45-2b1c3d4e5f60"},
        {"image_ids": []},
        {"image_ids": [str(uuid.uuid4()) for _ in range(6)]},
        {"image_ids": ["not-a-uuid"]},
    ],
)
def test_create_validation(env, overrides):
    body = _create_body([uuid.uuid4()], **overrides)
    res = env.client.post("/api/items", json=body, headers=ALICE)
    _error(res, 422, "validation_error")


def test_create_rejects_duplicate_image_ids(env):
    upload = add_upload(env.factory, env.alice.id)
    res = env.client.post("/api/items", json=_create_body([upload.id, upload.id]), headers=ALICE)
    _error(res, 422, "validation_error")
    assert _count(env.factory, ImageUpload) == 1


def test_create_signing_failure_rolls_back(env):
    upload = add_upload(env.factory, env.alice.id)
    env.storage.fail_sign = True
    res = env.client.post("/api/items", json=_create_body([upload.id]), headers=ALICE)
    _error(res, 503, "storage_unavailable")
    assert _count(env.factory, Item) == 0
    assert _count(env.factory, ImageUpload) == 1


def test_create_empty_brand_is_null(env):
    upload = add_upload(env.factory, env.alice.id)
    res = env.client.post("/api/items", json=_create_body([upload.id], brand="　"), headers=ALICE)
    assert res.status_code == 201 and res.json()["brand"] is None


# ====================================================================== I4 update


def test_update_fields(env):
    item = add_item(
        env.factory, env.alice.id, brand="NIKE", created_at=datetime(2026, 1, 1, tzinfo=UTC)
    )
    body = {"price": 2800, "brand": None, "condition": "fair", "category_id": str(CATEGORY_B)}
    res = env.client.patch(f"/api/items/{item.id}", json=body, headers=ALICE)
    assert res.status_code == 200, res.text
    detail = res.json()
    assert (detail["price"], detail["brand"], detail["condition"]) == (2800, None, "fair")
    assert detail["category"]["id"] == str(CATEGORY_B)
    assert detail["updated_at"] > detail["created_at"]
    stored = _item(env.factory, item.id)
    assert (stored.price, stored.brand) == (2800, None)


def test_update_empty_body_changes_nothing(env):
    item = add_item(env.factory, env.alice.id)
    res = env.client.patch(f"/api/items/{item.id}", json={}, headers=ALICE)
    assert res.status_code == 200 and res.json()["price"] == 3200


def test_update_permissions(env):
    item = add_item(env.factory, env.alice.id)
    _error(env.client.patch(f"/api/items/{item.id}", json={"price": 1}), 401, "unauthorized")
    _error(
        env.client.patch(f"/api/items/{item.id}", json={"price": 1}, headers=BOB), 403, "forbidden"
    )
    hidden = add_item(env.factory, env.alice.id, status="withdrawn")
    res = env.client.patch(f"/api/items/{hidden.id}", json={"price": 1}, headers=BOB)
    _error(res, 404, "not_found")
    res = env.client.patch(f"/api/items/{uuid.uuid4()}", json={"price": 1}, headers=ALICE)
    _error(res, 404, "not_found")
    assert _item(env.factory, item.id).price == 3200


@pytest.mark.parametrize("status", ["reserved", "sold", "withdrawn"])
def test_update_requires_listed(env, status):
    item = add_item(env.factory, env.alice.id, status=status)
    res = env.client.patch(f"/api/items/{item.id}", json={"price": 1}, headers=ALICE)
    _error(res, 409, "item_not_editable")


@pytest.mark.parametrize(
    "body",
    [{"status": "sold"}, {"name": None}, {"price": None}, {"image_ids": None}, {"price": "100"}],
)
def test_update_validation(env, body):
    item = add_item(env.factory, env.alice.id)
    _error(
        env.client.patch(f"/api/items/{item.id}", json=body, headers=ALICE), 422, "validation_error"
    )


def _images(factory, item_id) -> list[ItemImage]:
    with factory() as db:
        return list(
            db.scalars(
                select(ItemImage).where(ItemImage.item_id == item_id).order_by(ItemImage.sort_order)
            )
        )


def test_update_replaces_images(env):
    item = add_item(env.factory, env.alice.id, images=3)
    old = _images(env.factory, item.id)
    upload = add_upload(env.factory, env.alice.id)
    # 既存の 3 枚目と新しい画像を先頭に、1 枚目を末尾に。2 枚目は外す
    ids = [old[2].id, upload.id, old[0].id]
    res = env.client.patch(
        f"/api/items/{item.id}", json={"image_ids": [str(i) for i in ids]}, headers=ALICE
    )
    assert res.status_code == 200, res.text
    images = _images(env.factory, item.id)
    assert [i.storage_key for i in images] == [
        old[2].storage_key,
        upload.storage_key,
        old[0].storage_key,
    ]
    assert [i.sort_order for i in images] == [0, 1, 2]
    # 既存画像の ID は維持される
    assert images[0].id == old[2].id and images[2].id == old[0].id
    assert [i["id"] for i in res.json()["images"]] == [str(i.id) for i in images]
    assert _count(env.factory, ImageUpload) == 0
    # 外れた画像だけを commit 後に GCS から削除する
    assert env.storage.deleted == [old[1].storage_key]


def test_update_swaps_existing_images_without_unique_conflict(env):
    item = add_item(env.factory, env.alice.id, images=2)
    old = _images(env.factory, item.id)
    ids = [str(old[1].id), str(old[0].id)]
    res = env.client.patch(f"/api/items/{item.id}", json={"image_ids": ids}, headers=ALICE)
    assert res.status_code == 200, res.text
    assert [i.id for i in _images(env.factory, item.id)] == [old[1].id, old[0].id]
    assert env.storage.deleted == []


@pytest.mark.parametrize("case", ["other_item_image", "other_user_upload", "expired_upload"])
def test_update_with_invalid_images_rolls_back(env, case):
    item = add_item(env.factory, env.alice.id, images=2)
    old = _images(env.factory, item.id)
    mine = add_upload(env.factory, env.alice.id)
    other = {
        "other_item_image": lambda: _images(env.factory, add_item(env.factory, env.alice.id).id)[
            0
        ].id,
        "other_user_upload": lambda: add_upload(env.factory, env.bob.id).id,
        "expired_upload": lambda: add_upload(
            env.factory, env.alice.id, created_ago=timedelta(hours=25)
        ).id,
    }[case]()
    uploads_before = _count(env.factory, ImageUpload)
    ids = [str(old[0].id), str(mine.id), str(other)]
    res = env.client.patch(
        f"/api/items/{item.id}", json={"image_ids": ids, "price": 1}, headers=ALICE
    )
    _error(res, 400, "invalid_image")
    assert [i.id for i in _images(env.factory, item.id)] == [i.id for i in old]
    assert _count(env.factory, ImageUpload) == uploads_before
    assert _item(env.factory, item.id).price == 3200
    assert env.storage.deleted == []


def test_update_gcs_delete_failure_still_succeeds(env):
    item = add_item(env.factory, env.alice.id, images=2)
    old = _images(env.factory, item.id)
    env.storage.fail_delete = True
    res = env.client.patch(
        f"/api/items/{item.id}", json={"image_ids": [str(old[0].id)]}, headers=ALICE
    )
    assert res.status_code == 200
    assert len(_images(env.factory, item.id)) == 1


def test_update_commit_failure_keeps_removed_objects(env, monkeypatch):
    item = add_item(env.factory, env.alice.id, images=2)
    old = _images(env.factory, item.id)

    def broken_commit(self):
        raise OperationalError("COMMIT", {}, Exception("connection lost"))

    with monkeypatch.context() as m:
        m.setattr(Session, "commit", broken_commit)
        res = env.client.patch(
            f"/api/items/{item.id}", json={"image_ids": [str(old[0].id)]}, headers=ALICE
        )
    _error(res, 500, "internal_error")
    assert env.storage.deleted == []  # commit の成否が不明なので GCS は削除しない
    assert len(_images(env.factory, item.id)) == 2


# ====================================================================== I5 withdraw


def test_withdraw_is_idempotent_and_keeps_data(env):
    item = add_item(env.factory, env.alice.id, images=2)
    res = env.client.delete(f"/api/items/{item.id}", headers=ALICE)
    assert res.status_code == 204 and res.content == b""
    assert _item(env.factory, item.id).status == "withdrawn"
    assert env.client.delete(f"/api/items/{item.id}", headers=ALICE).status_code == 204
    assert len(_images(env.factory, item.id)) == 2  # 画像は削除しない
    assert env.storage.deleted == []
    assert env.client.get("/api/items").json()["total"] == 0


def test_withdraw_permissions_and_state(env):
    item = add_item(env.factory, env.alice.id)
    _error(env.client.delete(f"/api/items/{item.id}"), 401, "unauthorized")
    _error(env.client.delete(f"/api/items/{item.id}", headers=BOB), 403, "forbidden")
    hidden = add_item(env.factory, env.alice.id, status="withdrawn")
    _error(env.client.delete(f"/api/items/{hidden.id}", headers=BOB), 404, "not_found")
    _error(env.client.delete(f"/api/items/{uuid.uuid4()}", headers=ALICE), 404, "not_found")
    for status in ("reserved", "sold"):
        other = add_item(env.factory, env.alice.id, status=status)
        _error(env.client.delete(f"/api/items/{other.id}", headers=ALICE), 409, "item_not_editable")
        assert _item(env.factory, other.id).status == status
    assert _item(env.factory, item.id).status == "listed"


# ====================================================================== U5 user items


def test_user_items_default_excludes_withdrawn_even_for_owner(env):
    base = datetime(2026, 12, 1, tzinfo=UTC)
    made = {
        s: add_item(env.factory, env.alice.id, status=s, created_at=base + timedelta(minutes=i))
        for i, s in enumerate(["listed", "reserved", "sold", "withdrawn"])
    }
    add_item(env.factory, env.bob.id)
    for headers in ({}, ALICE, BOB):
        body = env.client.get(f"/api/users/{env.alice.id}/items", headers=headers).json()
        assert [i["id"] for i in body["items"]] == [
            str(made[s].id) for s in ("sold", "reserved", "listed")
        ]
        assert body["total"] == 3


def test_user_items_withdrawn_only_for_owner(env):
    item = add_item(env.factory, env.alice.id, status="withdrawn")
    url = f"/api/users/{env.alice.id}/items"
    res = env.client.get(url, params={"status": "withdrawn"}, headers=ALICE)
    assert [i["id"] for i in res.json()["items"]] == [str(item.id)]
    env.storage.signed.clear()
    _error(env.client.get(url, params={"status": "withdrawn"}, headers=BOB), 403, "forbidden")
    _error(env.client.get(url, params={"status": "withdrawn"}), 403, "forbidden")
    assert env.storage.signed == []


def test_user_items_filters_and_errors(env):
    add_item(env.factory, env.alice.id, status="sold")
    add_item(env.factory, env.alice.id)
    url = f"/api/users/{env.alice.id}/items"
    res = env.client.get(url, params={"status": "sold", "limit": 1})
    assert [i["status"] for i in res.json()["items"]] == ["sold"]
    _error(env.client.get(f"/api/users/{uuid.uuid4()}/items"), 404, "not_found")
    _error(env.client.get(url, params={"status": "deleted"}), 422, "validation_error")
    _error(env.client.get(url, headers={"Authorization": "Bearer bad"}), 401, "unauthorized")
