"""画像アップロード（I7）と画像処理の検証。DB はインメモリ SQLite、認証・GCS はフェイク。

同時アップロード時の件数上限（ユーザー単位の行ロック）は tests/test_items_postgres.py。
"""

import asyncio
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from starlette import formparsers

from app.integrations.storage import get_image_storage
from app.main import create_app
from app.models import ImageUpload, User
from app.models.image_upload import IMAGE_MAX_BYTES
from app.repositories import images as images_repo
from app.routers.images import MAX_REQUEST_BYTES
from app.services import image_processing
from app.services import images as images_service
from tests.items_helpers import (
    FakeImageStorage,
    add_upload,
    add_user,
    animated,
    create_engine_with_tables,
    image_bytes,
    jpeg_with_exif,
)
from tests.sqlite_users import install_db, install_verifier

TOKENS = {"tok-alice": "SYNTH-UID-alice", "tok-new": "SYNTH-UID-new"}
ALICE = {"Authorization": "Bearer tok-alice"}
KEY_RE = re.compile(r"^images/[0-9a-f-]{36}\.(jpg|png|webp)$")


@dataclass
class Env:
    app: object
    client: TestClient
    factory: sessionmaker[Session]
    storage: FakeImageStorage
    alice: User


@pytest.fixture
def env(monkeypatch):
    engine = create_engine_with_tables()
    factory = install_db(monkeypatch, engine)
    install_verifier(monkeypatch, TOKENS)
    storage = FakeImageStorage()
    app = create_app()
    app.dependency_overrides[get_image_storage] = lambda: storage
    alice = add_user(factory, TOKENS["tok-alice"], "ありす")
    with TestClient(app, raise_server_exceptions=False) as client:
        yield Env(app, client, factory, storage, alice)


def _upload(env, data: bytes, *, filename="photo.jpg", content_type="image/jpeg", headers=ALICE):
    files = {"file": (filename, data, content_type)}
    return env.client.post("/api/images", files=files, headers=headers)


def _error(res, status: int, code: str) -> None:
    assert res.status_code == status, res.text
    body = res.json()
    assert body["error"]["code"] == code
    assert body["error"]["details"] is None


def _rows(factory) -> int:
    with factory() as db:
        return db.scalar(select(func.count()).select_from(ImageUpload))


# ====================================================================== 正常系


def test_upload_jpeg(env):
    res = _upload(env, image_bytes("JPEG"))
    assert res.status_code == 201, res.text
    assert "location" not in res.headers
    body = res.json()
    assert set(body) == {"id", "content_type", "size_bytes", "created_at", "expires_at"}
    assert body["content_type"] == "image/jpeg"
    created = datetime.fromisoformat(body["created_at"])
    assert datetime.fromisoformat(body["expires_at"]) - created == timedelta(hours=24)
    [(key, (data, ctype))] = env.storage.objects.items()
    assert KEY_RE.match(key) and key.endswith(".jpg")
    assert ctype == "image/jpeg" and body["size_bytes"] == len(data)
    with env.factory() as db:
        row = db.get(ImageUpload, uuid.UUID(body["id"]))
        assert row.storage_key == key and row.uploader_id == env.alice.id


@pytest.mark.parametrize(
    ("fmt", "ctype", "ext"), [("PNG", "image/png", "png"), ("WEBP", "image/webp", "webp")]
)
def test_format_is_detected_from_content_not_client(env, fmt, ctype, ext):
    # クライアントの Content-Type・拡張子（JPEG と偽装）は信用しない
    res = _upload(env, image_bytes(fmt), filename="evil.jpg", content_type="image/jpeg")
    assert res.status_code == 201, res.text
    assert res.json()["content_type"] == ctype
    [key] = env.storage.objects
    assert key.endswith(f".{ext}")
    assert Image.open(BytesIO(env.storage.objects[key][0])).format == fmt


def test_exif_orientation_applied_and_metadata_removed(env):
    res = _upload(env, jpeg_with_exif(orientation=6, size=(40, 20)))
    assert res.status_code == 201
    [(data, _)] = env.storage.objects.values()
    img = Image.open(BytesIO(data))
    assert img.size == (20, 40)  # 90 度回転が反映される
    assert len(img.getexif()) == 0  # Orientation・カメラ・GPS を含む EXIF を引き継がない
    assert "icc_profile" not in img.info and "exif" not in img.info
    assert b"SYNTH-CAMERA" not in data


def test_png_metadata_removed():
    from PIL import PngImagePlugin

    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "SYNTH-SECRET-LOCATION")
    out = BytesIO()
    Image.new("RGBA", (8, 8), (1, 2, 3, 100)).save(out, "PNG", pnginfo=info, icc_profile=b"\0" * 64)
    processed = image_processing.process_image(out.getvalue())
    assert b"SYNTH-SECRET-LOCATION" not in processed.data
    img = Image.open(BytesIO(processed.data))
    assert img.mode == "RGBA" and "icc_profile" not in img.info and not img.text


def test_mpo_from_smartphone_is_treated_as_jpeg():
    # 付属画像（MPF）を持つ JPEG は Pillow では MPO（複数フレーム）になるが、アニメーションではない
    primary = Image.new("RGB", (32, 16), (250, 0, 0))
    extra = Image.new("RGB", (8, 8), (0, 0, 250))
    out = BytesIO()
    primary.save(out, "MPO", save_all=True, append_images=[extra])
    assert Image.open(BytesIO(out.getvalue())).format == "MPO"
    processed = image_processing.process_image(out.getvalue())
    assert processed.content_type == "image/jpeg" and processed.extension == "jpg"
    img = Image.open(BytesIO(processed.data))
    assert img.format == "JPEG" and img.size == (32, 16)
    assert getattr(img, "n_frames", 1) == 1


def test_webp_with_exif_removed():
    out = BytesIO()
    exif = Image.Exif()
    exif[0x010F] = "SYNTH-CAMERA"
    Image.new("RGB", (8, 8)).save(out, "WEBP", exif=exif.tobytes())
    processed = image_processing.process_image(out.getvalue())
    assert b"SYNTH-CAMERA" not in processed.data
    assert len(Image.open(BytesIO(processed.data)).getexif()) == 0


# ====================================================================== 不正な画像


@pytest.mark.parametrize(
    ("data", "status", "code"),
    [
        (image_bytes("GIF", mode="L"), 415, "unsupported_media_type"),
        (image_bytes("BMP"), 415, "unsupported_media_type"),
        (b"%PDF-1.4 not an image", 415, "unsupported_media_type"),
        (image_bytes("JPEG", size=(64, 64))[:200], 415, "corrupted_image"),
        (b"\x89PNG\r\n\x1a\n" + b"\0" * 50, 415, "corrupted_image"),
        (animated("PNG"), 415, "animated_image_not_supported"),
        (animated("WEBP"), 415, "animated_image_not_supported"),
        (animated("GIF"), 415, "unsupported_media_type"),
        (b"", 413, "payload_too_large"),
    ],
)
def test_rejects_invalid_images(env, data, status, code):
    _error(_upload(env, data), status, code)
    assert env.storage.objects == {}
    assert _rows(env.factory) == 0


def test_rejects_too_many_pixels_before_decoding(env):
    data = image_bytes("PNG", size=(5000, 4001), mode="L")  # 20,005,000 画素（ファイルは小さい）
    assert len(data) < IMAGE_MAX_BYTES
    _error(_upload(env, data), 413, "image_dimensions_too_large")
    assert env.storage.objects == {}


def test_accepts_exactly_max_pixels():
    processed = image_processing.process_image(image_bytes("PNG", size=(5000, 4000), mode="L"))
    assert processed.content_type == "image/png"


def test_processed_image_too_large(env, monkeypatch):
    monkeypatch.setattr(image_processing, "_encode", lambda img, fmt: b"x" * (IMAGE_MAX_BYTES + 1))
    _error(_upload(env, image_bytes("JPEG")), 413, "processed_image_too_large")
    assert env.storage.objects == {}


def test_file_over_5mib_is_rejected(env):
    data = image_bytes("JPEG") + b"\0" * IMAGE_MAX_BYTES  # 5 MiB 超（リクエスト全体は 6 MiB 以下）
    _error(_upload(env, data), 413, "payload_too_large")
    assert env.storage.objects == {}


def test_missing_file_is_422(env):
    res = env.client.post("/api/images", data={"other": "x"}, headers=ALICE)
    assert res.status_code == 422
    assert res.json()["error"]["details"][0]["loc"][:2] == ["body", "file"]


def test_upload_requires_registered_user(env):
    res = _upload(env, image_bytes(), headers={})
    assert res.status_code == 401 and res.json()["error"]["code"] == "unauthorized"
    res = _upload(env, image_bytes(), headers={"Authorization": "Bearer tok-new"})
    assert res.status_code == 403 and res.json()["error"]["code"] == "user_not_registered"
    assert env.storage.objects == {}


# ========================================== リクエスト全体の上限（実データ量）


def test_request_over_6mib_with_content_length(env):
    data = b"\0" * (MAX_REQUEST_BYTES + 1)
    _error(_upload(env, data), 413, "payload_too_large")


def _multipart_chunks(total_body: int, chunk: int = 64 * 1024):
    head = (
        b'--BOUNDARY\r\nContent-Disposition: form-data; name="file"; filename="a.jpg"\r\n'
        b"Content-Type: image/jpeg\r\n\r\n"
    )
    sent = 0
    yield head
    sent += len(head)
    while sent < total_body:
        n = min(chunk, total_body - sent)
        yield b"\xff" * n
        sent += n
    yield b"\r\n--BOUNDARY--\r\n"


def _run_asgi(app, headers: list[tuple[bytes, bytes]], total_body: int):
    """Content-Length を付けない／偽る本文を ASGI で直接送り、読まれたチャンク数も返す。"""
    chunks = list(_multipart_chunks(total_body))
    state = {"read": 0, "messages": []}

    async def receive():
        i = state["read"]
        state["read"] += 1
        if i < len(chunks):
            return {"type": "http.request", "body": chunks[i], "more_body": i < len(chunks) - 1}
        return {"type": "http.disconnect"}

    async def send(message):
        state["messages"].append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/images",
        "raw_path": b"/api/images",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"multipart/form-data; boundary=BOUNDARY"),
            (b"authorization", b"Bearer tok-alice"),
            *headers,
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))
    start = next(m for m in state["messages"] if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in state["messages"] if m["type"] == "http.response.body"
    )
    return start["status"], body, state["read"], len(chunks)


@pytest.mark.parametrize(
    "headers",
    [[], [(b"content-length", b"1000")], [(b"transfer-encoding", b"chunked")]],
    ids=["no-content-length", "under-declared", "chunked"],
)
def test_request_limit_counts_received_bytes(env, headers, monkeypatch):
    # 強参照を保持し、GC による close ではテストが通らないようにする。
    files = []
    original = formparsers.SpooledTemporaryFile

    def track_file(*args, **kwargs):
        file = original(*args, **kwargs)
        files.append(file)
        return file

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", track_file)
    status, body, read, total_chunks = _run_asgi(env.app, headers, total_body=8 * 1024 * 1024)
    assert status == 413
    assert b'"payload_too_large"' in body
    # 6 MiB を超えた時点で受信を打ち切る（残りの本文を読まない）
    assert files and all(file.closed for file in files)
    assert read < total_chunks
    assert read * 64 * 1024 <= MAX_REQUEST_BYTES + 2 * 64 * 1024
    assert env.storage.objects == {}


def test_request_within_limit_without_content_length_is_processed(env):
    # 6 MiB 以下なら上限には掛からず、通常の画像の検証に進む（中身は画像ではないので 415）
    status, body, _, _ = _run_asgi(env.app, [], total_body=1024 * 1024)
    assert status == 415 and b'"unsupported_media_type"' in body


# ====================================================================== 件数の上限


def test_limit_of_20_active_uploads(env):
    for _ in range(20):
        add_upload(env.factory, env.alice.id)
    _error(_upload(env, image_bytes()), 409, "upload_limit_exceeded")
    assert env.storage.objects == {}  # 事前確認で GCS へのアップロードを省く


def test_expired_uploads_do_not_count(env):
    for _ in range(19):
        add_upload(env.factory, env.alice.id)
    for _ in range(5):
        add_upload(env.factory, env.alice.id, created_ago=timedelta(hours=25))
    assert _upload(env, image_bytes()).status_code == 201
    _error(_upload(env, image_bytes()), 409, "upload_limit_exceeded")


def test_limit_reached_after_gcs_upload_deletes_object(env, monkeypatch):
    # 事前確認の後に別のリクエストが上限に達した場合（ロック付きの再確認で 409）
    counts = iter([0, 20])
    monkeypatch.setattr(images_repo, "count_active", lambda db, uid, now: next(counts))
    _error(_upload(env, image_bytes()), 409, "upload_limit_exceeded")
    assert len(env.storage.deleted) == 1 and env.storage.objects == {}
    assert _rows(env.factory) == 0


# ====================================================================== GCS / DB の障害


def test_gcs_upload_failure_is_503_without_db_row(env, caplog):
    env.storage.fail_upload = True
    _error(_upload(env, image_bytes()), 503, "storage_unavailable")
    assert _rows(env.factory) == 0
    assert "tok-alice" not in caplog.text


def test_db_failure_before_commit_deletes_object(env, monkeypatch):
    def broken_add(db, upload):
        raise OperationalError("INSERT", {}, Exception("SYNTH-DB-SECRET"))

    monkeypatch.setattr(images_repo, "add", broken_add)
    _error(_upload(env, image_bytes()), 500, "internal_error")
    assert len(env.storage.deleted) == 1 and env.storage.objects == {}


def test_compensation_failure_is_swallowed(env, monkeypatch):
    counts = iter([0, 20])
    monkeypatch.setattr(images_repo, "count_active", lambda db, uid, now: next(counts))
    env.storage.fail_delete = True
    _error(_upload(env, image_bytes()), 409, "upload_limit_exceeded")


def test_commit_failure_keeps_object(env, monkeypatch, caplog):
    def broken_commit(self):
        raise OperationalError("COMMIT", {}, Exception("SYNTH-DB-SECRET"))

    with monkeypatch.context() as m:
        m.setattr(Session, "commit", broken_commit)
        _error(_upload(env, image_bytes()), 500, "internal_error")
    # commit の成否が不明なので GCS のオブジェクトは削除しない（回収スクリプトに任せる）
    assert env.storage.deleted == [] and len(env.storage.objects) == 1
    assert "SYNTH-DB-SECRET" not in caplog.text


def test_deadline_exceeded_before_commit(env, monkeypatch):
    ticks = iter([0.0, images_service.UPLOAD_DEADLINE_SECONDS + 1])
    monkeypatch.setattr(images_service, "monotonic", lambda: next(ticks))
    _error(_upload(env, image_bytes()), 503, "storage_unavailable")
    assert _rows(env.factory) == 0
    assert len(env.storage.deleted) == 1 and env.storage.objects == {}


def test_processing_slot_wait_is_bounded(env, monkeypatch):
    monkeypatch.setattr(image_processing, "PROCESSING_WAIT_SECONDS", 0.05)
    slots = image_processing._PROCESSING_SLOTS
    held = [slots.acquire(), slots.acquire()]  # 2 枠とも処理中
    try:
        _error(_upload(env, image_bytes()), 503, "service_unavailable")
    finally:
        for _ in held:
            slots.release()
    assert env.storage.objects == {}
