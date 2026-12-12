"""画像の回収スクリプト（scripts/cleanup_images.py）の検証。DB は SQLite、GCS はフェイク。"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.models import ImageUpload, ItemImage
from scripts import cleanup_images
from scripts.cleanup_images import StoredObject, cleanup_expired, cleanup_orphans
from tests.items_helpers import add_item, add_upload, add_user, create_engine_with_tables


class FakeAdminBucket:
    def __init__(self, objects: list[StoredObject] | None = None) -> None:
        self.objects = {o.name: o for o in objects or []}
        self.deleted: list[tuple[str, int | None]] = []
        self.fail = False

    def list_objects(self, prefix: str):
        return list(self.objects.values())

    def delete(self, name: str, generation: int | None) -> bool:
        if self.fail:
            raise RuntimeError("SYNTH-GCS-FAILURE")
        obj = self.objects.get(name)
        if obj is None or (generation is not None and obj.generation != generation):
            return False
        self.deleted.append((name, generation))
        del self.objects[name]
        return True


@pytest.fixture
def factory() -> sessionmaker[Session]:
    return sessionmaker(bind=create_engine_with_tables(), autoflush=False, expire_on_commit=False)


@pytest.fixture
def user(factory):
    return add_user(factory, "SYNTH-UID-cleanup", "かいしゅう")


def _upload_keys(factory) -> set[str]:
    with factory() as db:
        return set(db.scalars(select(ImageUpload.storage_key)))


# ====================================================================== 期限切れ（§9.4）


def test_expired_dry_run_is_default_and_deletes_nothing(factory, user):
    add_upload(factory, user.id, created_ago=timedelta(hours=26))
    bucket = FakeAdminBucket()
    stats = cleanup_expired(factory, bucket, datetime.now(UTC), execute=False)
    assert stats.candidates == 1
    assert len(_upload_keys(factory)) == 1 and bucket.deleted == []


def test_expired_execute_respects_grace_period(factory, user):
    old = add_upload(factory, user.id, created_ago=timedelta(hours=26))  # 期限切れから 2 時間
    recent = add_upload(factory, user.id, created_ago=timedelta(hours=24, minutes=30))  # 30 分
    active = add_upload(factory, user.id)
    bucket = FakeAdminBucket([StoredObject(old.storage_key, datetime(2026, 1, 1, tzinfo=UTC), 7)])
    stats = cleanup_expired(factory, bucket, datetime.now(UTC), execute=True, batch_size=1)
    assert (stats.db_deleted, stats.gcs_deleted, stats.failures) == (1, 1, 0)
    assert _upload_keys(factory) == {recent.storage_key, active.storage_key}
    assert bucket.deleted == [(old.storage_key, None)]


def test_expired_commit_failure_keeps_objects(factory, user, monkeypatch):
    old = add_upload(factory, user.id, created_ago=timedelta(hours=26))
    bucket = FakeAdminBucket([StoredObject(old.storage_key, datetime(2026, 1, 1, tzinfo=UTC), 1)])

    def broken_commit(self):
        raise OperationalError("COMMIT", {}, Exception("lost"))

    with monkeypatch.context() as m:
        m.setattr(Session, "commit", broken_commit)
        stats = cleanup_expired(factory, bucket, datetime.now(UTC), execute=True)
    assert stats.failures == 1 and bucket.deleted == []


def test_expired_gcs_failure_is_counted(factory, user):
    add_upload(factory, user.id, created_ago=timedelta(hours=26))
    bucket = FakeAdminBucket()
    bucket.fail = True
    stats = cleanup_expired(factory, bucket, datetime.now(UTC), execute=True)
    assert stats.db_deleted == 1 and stats.failures == 1


# ====================================================================== 孤立オブジェクト（§9.6）


def test_orphans_only_unreferenced_old_objects_are_deleted(factory, user):
    now = datetime.now(UTC)
    old = now - timedelta(hours=3)
    item = add_item(factory, user.id, images=1)
    with factory() as db:
        linked_key = db.scalar(select(ItemImage.storage_key).where(ItemImage.item_id == item.id))
    pending = add_upload(factory, user.id, created_ago=timedelta(hours=26))  # 期限切れでも行がある
    objects = [
        StoredObject(linked_key, old, 1),  # 商品に紐付け済み → 残す
        StoredObject(pending.storage_key, old, 2),  # image_uploads に行がある → 残す
        StoredObject("images/orphan-old.jpg", old, 3),  # どこからも参照されない → 削除
        StoredObject("images/orphan-new.jpg", now - timedelta(minutes=90), 4),  # 2 時間未満 → 残す
        StoredObject("other/old.jpg", old, 5),  # images/ 以外 → 対象外
    ]
    bucket = FakeAdminBucket(objects)

    dry = cleanup_orphans(factory, bucket, now, execute=False)
    assert dry.candidates == 1 and bucket.deleted == []

    stats = cleanup_orphans(factory, bucket, now, execute=True, batch_size=2)
    assert (stats.candidates, stats.gcs_deleted) == (1, 1)
    assert bucket.deleted == [("images/orphan-old.jpg", 3)]  # 世代を指定して削除


def test_orphan_deletion_skips_changed_generation(factory):
    now = datetime.now(UTC)
    obj = StoredObject("images/orphan.jpg", now - timedelta(hours=3), 1)
    bucket = FakeAdminBucket([obj])
    bucket.objects[obj.name] = StoredObject(obj.name, obj.created_at, 2)  # 確認後に世代が変わった
    bucket.list_objects = lambda prefix: [obj]
    stats = cleanup_orphans(factory, bucket, now, execute=True)
    assert stats.gcs_skipped == 1 and bucket.deleted == []


# ====================================================================== CLI


def test_main_is_dry_run_by_default(monkeypatch, factory, user, capsys):
    add_upload(factory, user.id, created_ago=timedelta(hours=26))
    bucket = FakeAdminBucket()

    class FakeSettings:
        gcs_bucket_name = "synthetic-bucket"

    monkeypatch.setattr("app.config.get_settings", lambda: FakeSettings())
    monkeypatch.setattr("app.db.get_session_factory", lambda: factory)
    monkeypatch.setattr(cleanup_images, "GcsAdminBucket", lambda name: bucket)
    assert cleanup_images.main([]) == cleanup_images.EXIT_OK
    out = capsys.readouterr().out
    assert "確認モード" in out and "synthetic-bucket" not in out
    assert len(_upload_keys(factory)) == 1 and bucket.deleted == []


def test_main_without_configuration(monkeypatch, capsys):
    monkeypatch.setattr("app.db.get_session_factory", lambda: None)
    assert cleanup_images.main(["--execute"]) == cleanup_images.EXIT_NOT_RUN
