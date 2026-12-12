"""商品・画像 API のテスト用ヘルパー。

- 全テーブルを持つインメモリ SQLite（行ロック・同時実行は tests/test_items_postgres.py で検証）
- メモリ上のフェイクの画像ストレージ（GCS・IAM に接続しない）
- テスト画像の生成
"""

import threading
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from io import BytesIO

from PIL import Image
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.integrations.storage import StorageUnavailableError
from app.models import Base, Category, ImageUpload, Item, ItemImage, User

CATEGORY_A = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
CATEGORY_B = uuid.UUID("00000000-0000-4000-8000-0000000000b2")
SIGNED_PREFIX = "https://storage.example.test/"


def create_engine_with_tables() -> Engine:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )

    @event.listens_for(engine, "connect")
    def _register_functions(dbapi_conn, _record) -> None:
        # CHECK 制約（char_length(btrim(...)) > 0）を SQLite でも評価できるようにする
        dbapi_conn.create_function("char_length", 1, len)
        dbapi_conn.create_function("btrim", 1, lambda s: s.strip(" "))

    Base.metadata.create_all(engine)  # テスト専用の使い捨て DB（アプリでは使わない）
    with Session(engine) as db:
        db.add_all(
            [
                Category(id=CATEGORY_A, name="レディース", sort_order=10),
                Category(id=CATEGORY_B, name="メンズ", sort_order=20),
            ]
        )
        db.commit()
    return engine


class FakeImageStorage:
    """ImageStorage のフェイク。URL は固定の書式で、呼び出しを記録する。"""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.signed: list[str] = []
        self.deleted: list[str] = []
        self.fail_upload = False
        self.fail_delete = False
        self.fail_sign = False
        self._lock = threading.Lock()

    def upload(self, storage_key: str, data: bytes, content_type: str) -> None:
        if self.fail_upload:
            raise StorageUnavailableError()
        with self._lock:
            if storage_key in self.objects:  # if_generation_match=0 の再現
                raise StorageUnavailableError()
            self.objects[storage_key] = (data, content_type)

    def delete(self, storage_key: str) -> None:
        if self.fail_delete:
            raise StorageUnavailableError()
        with self._lock:
            self.deleted.append(storage_key)
            self.objects.pop(storage_key, None)

    def signed_url(self, storage_key: str) -> str:
        return self.signed_urls([storage_key])[storage_key]

    def signed_urls(self, storage_keys: Sequence[str]) -> dict[str, str]:
        if self.fail_sign and storage_keys:
            raise StorageUnavailableError()
        with self._lock:
            self.signed.extend(storage_keys)
        return {key: f"{SIGNED_PREFIX}{key}?X-Goog-Signature=fake" for key in storage_keys}


def add_user(factory: sessionmaker[Session], uid: str, name: str) -> User:
    with factory() as db:
        user = User(firebase_uid=uid, display_name=name)
        db.add(user)
        db.commit()
        db.refresh(user)
        return user


def add_upload(
    factory: sessionmaker[Session],
    uploader_id: uuid.UUID,
    *,
    created_ago: timedelta = timedelta(0),
    storage_key: str | None = None,
) -> ImageUpload:
    """未紐付け画像の行（有効期限は作成から 24 時間）。created_ago=25h なら期限切れ 1 時間後。"""
    created = datetime.now(UTC) - created_ago
    with factory() as db:
        upload = ImageUpload(
            id=uuid.uuid4(),
            uploader_id=uploader_id,
            storage_key=storage_key or f"images/{uuid.uuid4()}.jpg",
            content_type="image/jpeg",
            size_bytes=100,
            created_at=created,
            expires_at=created + timedelta(hours=24),
        )
        db.add(upload)
        db.commit()
        return upload


def add_item(
    factory: sessionmaker[Session],
    seller_id: uuid.UUID,
    *,
    name: str = "白スニーカー",
    description: str = "数回着用しました",
    brand: str | None = None,
    price: int = 3200,
    status: str = "listed",
    condition: str = "good",
    category_id: uuid.UUID = CATEGORY_A,
    images: int = 1,
    created_at: datetime | None = None,
) -> Item:
    with factory() as db:
        item = Item(
            id=uuid.uuid4(),
            seller_id=seller_id,
            category_id=category_id,
            name=name,
            description=description,
            brand=brand,
            price=price,
            status=status,
            condition=condition,
        )
        if created_at is not None:
            item.created_at = created_at
            item.updated_at = created_at
        db.add(item)
        db.flush()
        for i in range(images):
            db.add(
                ItemImage(
                    id=uuid.uuid4(),
                    item_id=item.id,
                    storage_key=f"images/{uuid.uuid4()}.jpg",
                    sort_order=i,
                )
            )
        db.commit()
        return item


# ---------------------------------------------------------------------- テスト画像


def image_bytes(
    fmt: str = "JPEG", size: tuple[int, int] = (40, 30), mode: str = "RGB", **kw
) -> bytes:
    out = BytesIO()
    Image.new(mode, size, (200, 30, 30) if mode == "RGB" else 128).save(out, fmt, **kw)
    return out.getvalue()


def jpeg_with_exif(orientation: int = 6, size: tuple[int, int] = (40, 20)) -> bytes:
    img = Image.new("RGB", size, (10, 120, 200))
    exif = Image.Exif()
    exif[0x0112] = orientation  # Orientation
    exif[0x010F] = "SYNTH-CAMERA"  # Make
    exif[0x8825] = {0x0001: "N", 0x0002: (35.0, 41.0, 0.0)}  # GPS
    out = BytesIO()
    img.save(out, "JPEG", exif=exif.tobytes(), icc_profile=b"\x00" * 64)
    return out.getvalue()


def animated(fmt: str) -> bytes:
    frames = [Image.new("RGB", (16, 16), c) for c in ((255, 0, 0), (0, 255, 0))]
    out = BytesIO()
    frames[0].save(out, fmt, save_all=True, append_images=frames[1:], duration=100, loop=0)
    return out.getvalue()
