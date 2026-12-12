"""商品・画像の同時実行と DB 制約の実 PostgreSQL 16 での検証（docs/architecture.md §9.3）。

tests/test_migration_postgres.py と同じ使い捨て PostgreSQL（compose とは別ポート・ボリュームなし）:

    docker run -d --rm --name furima-pg-test-items -p 127.0.0.1:55432:5432 \\
        -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=furima postgres:16
    MIGRATION_TEST_PG_PORT=55432 pytest -q tests/test_items_postgres.py
    docker stop furima-pg-test-items

テストの最初と最後に downgrade base を実行し、空の状態に戻す。
"""

import argparse
import os
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

from app.errors import AppError
from app.models import Category, ImageUpload, Item, ItemImage, User
from app.repositories import images as images_repo
from app.repositories import items as items_repo
from app.schemas.items import ItemCreate, ItemUpdate
from app.services import images as images_service
from app.services import items as items_service
from tests.items_helpers import FakeImageStorage, image_bytes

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
        url, connect_args={"hostaddr": "127.0.0.1"}, pool_size=20, max_overflow=0
    )
    alembic("downgrade", "base")
    alembic("upgrade", "head")
    try:
        yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    finally:
        engine.dispose()
        alembic("downgrade", "base")


def _user(factory, uid: str) -> User:
    with factory() as db:
        user = User(firebase_uid=uid, display_name=uid[-8:])
        db.add(user)
        db.commit()
        return user


def _category(factory) -> uuid.UUID:
    with factory() as db:
        return db.scalars(select(Category.id).order_by(Category.sort_order)).first()


def _upload_row(factory, user_id, created_ago=timedelta(0)) -> ImageUpload:
    now = datetime.now(UTC) - created_ago
    with factory() as db:
        row = ImageUpload(
            id=uuid.uuid4(),
            uploader_id=user_id,
            storage_key=f"images/{uuid.uuid4()}.jpg",
            content_type="image/jpeg",
            size_bytes=10,
            created_at=now,
            expires_at=now + timedelta(hours=24),
        )
        db.add(row)
        db.commit()
        return row


def _create(factory, storage, user, image_ids, category_id):
    body = ItemCreate(
        name="商品",
        description="説明",
        condition="good",
        price=1000,
        category_id=category_id,
        image_ids=image_ids,
    )
    with factory() as db:
        return items_service.create_item(db, storage, user, body)


def _run_concurrently(workers: int, fn) -> list[str]:
    barrier = threading.Barrier(workers)
    results: list[str] = []
    lock = threading.Lock()

    def run(i: int) -> None:
        barrier.wait()
        try:
            fn(i)
            outcome = "ok"
        except AppError as e:
            outcome = e.code
        except Exception as e:  # noqa: BLE001
            outcome = type(e).__name__
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_concurrent_uploads_never_exceed_limit(factory):
    user = _user(factory, "SYNTH-UID-uploader")
    for _ in range(17):
        _upload_row(factory, user.id)
    _upload_row(factory, user.id, created_ago=timedelta(hours=30))  # 期限切れは数えない
    storage = FakeImageStorage()
    data = image_bytes("JPEG")

    def upload(_: int) -> None:
        with factory() as db:
            images_service.upload(db, storage, user, data)

    results = _run_concurrently(8, upload)
    assert sorted(results) == ["ok"] * 3 + ["upload_limit_exceeded"] * 5
    with factory() as db:
        active = images_repo.count_active(db, user.id, datetime.now(UTC))
        new_keys = set(
            db.scalars(select(ImageUpload.storage_key).where(ImageUpload.size_bytes > 10))
        )
    assert active == 20
    # 上限超過で失敗した分の GCS オブジェクトは削除され、DB 行のあるものだけが残る
    assert set(storage.objects) == new_keys


def test_upload_lock_allows_listing_foreign_key(factory):
    user = _user(factory, "SYNTH-UID-seller")
    category = _category(factory)
    upload = _upload_row(factory, user.id)
    statements = []
    with factory() as uploader, factory() as seller:

        @sqlalchemy.event.listens_for(uploader.connection(), "before_cursor_execute")
        def capture_sql(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        images_repo.lock_user(uploader, user.id)
        assert statements[-1].endswith("FOR NO KEY UPDATE")
        # アップロード側がロックを保持したまま、別接続で出品を完了できる。
        seller.execute(text("SET LOCAL lock_timeout = '1s'"))
        _create(lambda: seller, FakeImageStorage(), user, [upload.id], category)


def test_same_image_used_by_two_concurrent_creates(factory):
    user = _user(factory, "SYNTH-UID-seller")
    category = _category(factory)
    upload = _upload_row(factory, user.id)
    storage = FakeImageStorage()

    results = _run_concurrently(2, lambda i: _create(factory, storage, user, [upload.id], category))
    assert sorted(results) == ["invalid_image", "ok"]
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Item)) == 1
        assert db.scalar(select(func.count()).select_from(ItemImage)) == 1
        assert db.scalar(select(func.count()).select_from(ImageUpload)) == 0


def test_invalid_image_rolls_back_item_and_uploads(factory):
    user = _user(factory, "SYNTH-UID-seller")
    other = _user(factory, "SYNTH-UID-other")
    mine = _upload_row(factory, user.id)
    theirs = _upload_row(factory, other.id)
    with pytest.raises(AppError) as info:
        _create(factory, FakeImageStorage(), user, [mine.id, theirs.id], _category(factory))
    assert info.value.code == "invalid_image"
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Item)) == 0
        assert db.scalar(select(func.count()).select_from(ImageUpload)) == 2


def test_image_reorder_on_postgres_unique_constraints(factory):
    user = _user(factory, "SYNTH-UID-seller")
    uploads = [_upload_row(factory, user.id) for _ in range(3)]
    storage = FakeImageStorage()
    detail = _create(factory, storage, user, [u.id for u in uploads], _category(factory))
    ids = [img.id for img in detail.images]
    new = _upload_row(factory, user.id)
    with factory() as db:
        updated = items_service.update_item(
            db, storage, user, detail.id, ItemUpdate(image_ids=[ids[2], new.id, ids[0]])
        )
    assert [img.id for img in updated.images][::2] == [ids[2], ids[0]]
    assert [img.sort_order for img in updated.images] == [0, 1, 2]
    assert storage.deleted == [uploads[1].storage_key]


def _purchase_like_update(factory, item_id, results: dict) -> None:
    """BE-04 の購入（UPDATE items … WHERE status='listed' RETURNING price）を模した文。"""
    with factory() as db:
        row = db.execute(
            text(
                "UPDATE items SET status='reserved', updated_at=now() "
                "WHERE id=:id AND status='listed' RETURNING price"
            ),
            {"id": item_id},
        ).first()
        db.commit()
        results["purchase"] = row[0] if row else None


def test_edit_and_purchase_are_serialized_by_item_lock(factory):
    user = _user(factory, "SYNTH-UID-seller")
    detail = _create(
        factory, FakeImageStorage(), user, [_upload_row(factory, user.id).id], _category(factory)
    )
    results: dict = {}
    with factory() as db:
        item = items_repo.get_for_update(db, detail.id)  # 編集側が行ロックを保持
        buyer = threading.Thread(target=_purchase_like_update, args=(factory, detail.id, results))
        buyer.start()
        buyer.join(timeout=0.5)
        assert buyer.is_alive()  # 購入側の UPDATE はロック解放まで待つ
        item.price = 5000
        db.commit()
    buyer.join(timeout=5)
    assert results["purchase"] == 5000  # 編集後の価格で照合される


def test_withdraw_and_purchase_only_one_succeeds(factory):
    user = _user(factory, "SYNTH-UID-seller")
    storage = FakeImageStorage()
    category = _category(factory)

    # 取り消し（行ロック → withdrawn → commit）の途中に購入 → 購入側の条件付き UPDATE は 0 件
    first = _create(factory, storage, user, [_upload_row(factory, user.id).id], category)
    results: dict = {}
    with factory() as db:
        item = items_repo.get_for_update(db, first.id)
        buyer = threading.Thread(target=_purchase_like_update, args=(factory, first.id, results))
        buyer.start()
        buyer.join(timeout=0.5)
        assert buyer.is_alive()
        item.status = "withdrawn"
        db.commit()
    buyer.join(timeout=5)
    assert results["purchase"] is None
    with factory() as db:
        assert db.get(Item, first.id).status == "withdrawn"

    # 購入が先 → 取り消しは 409
    second = _create(factory, storage, user, [_upload_row(factory, user.id).id], category)
    _purchase_like_update(factory, second.id, results)
    with factory() as db, pytest.raises(AppError) as info:
        items_service.withdraw_item(db, user, second.id)
    assert info.value.code == "item_not_editable"


def test_referenced_keys_sees_image_during_link_transaction(factory):
    user = _user(factory, "SYNTH-UID-seller")
    upload = _upload_row(factory, user.id)
    with factory() as linker, factory() as checker:
        item = items_repo.add(
            linker,
            Item(
                id=uuid.uuid4(),
                seller_id=user.id,
                category_id=_category(factory),
                name="n",
                description="d",
                condition="good",
                price=1,
                status="listed",
            ),
        )
        consumed = images_repo.consume(linker, [upload.id], user.id, datetime.now(UTC))
        items_repo.replace_images(linker, item.id, [(uuid.uuid4(), consumed[upload.id])])
        # 移動の途中（未 commit）でも、回収側の 1 文の確認では参照ありに見える
        assert images_repo.referenced_keys(checker, [upload.storage_key]) == {upload.storage_key}
        checker.rollback()
        linker.commit()
        assert images_repo.referenced_keys(checker, [upload.storage_key]) == {upload.storage_key}


def test_expired_cleanup_waits_for_concurrent_link(factory):
    """回収と商品登録が同じ行を同時に DELETE しても、一方だけが処理権を得る（§9.4）。"""
    user = _user(factory, "SYNTH-UID-seller")
    upload = _upload_row(factory, user.id)
    results: dict = {}
    with factory() as linker:
        assert images_repo.consume(linker, [upload.id], user.id, datetime.now(UTC))

        def cleanup() -> None:
            with factory() as db:
                # 猶予を無視して強制的に対象にする（行ロックの待ちを確認するため）
                results["keys"] = images_repo.delete_expired(
                    db, datetime.now(UTC) + timedelta(days=2), 100
                )
                db.commit()

        t = threading.Thread(target=cleanup)
        t.start()
        t.join(timeout=0.5)
        assert t.is_alive()  # 商品登録側のトランザクション終了を待つ
        linker.commit()
    t.join(timeout=5)
    assert results["keys"] == []  # 商品登録が先 → 回収側は 0 件（GCS を削除しない）
