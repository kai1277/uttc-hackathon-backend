"""画像アップロードのユースケース（I7。docs/database-schema.md §9.2）。commit はここで行う。

処理順序: 検証・再エンコード → 件数の事前確認 → GCS（新しいキー、上書き禁止）→ DB（ユーザー単位の
ロック・件数の確認・INSERT）→ commit。

- commit を呼ぶ前の失敗は rollback が確実なので、GCS のオブジェクトを即時に削除する
  （ベストエフォート）。
- commit 自体が例外になった場合は成否が不明なので削除しない
  （回収スクリプトが DB を確認して判断する）。
- GCS への書き込み開始から commit までに処理期限（UPLOAD_DEADLINE_SECONDS）を設け、超えたら
  DB 登録を完了させない。回収の猶予（2 時間）より十分短いので、「2 時間を超えて参照されていない
  オブジェクトは後から参照されない」という前提が保たれる（§9.6）。
"""

import time
import uuid
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.errors import ConflictError
from app.integrations.storage import ImageStorage, StorageUnavailableError
from app.models import ImageUpload, User
from app.models.image_upload import IMAGE_UPLOAD_TTL
from app.repositories import images as images_repo
from app.safe_logging import classify_exception, logger
from app.services.image_processing import process_image

MAX_ACTIVE_UPLOADS = 20
# GCS への書き込み開始から commit 直前までの上限（秒）。回収の猶予 2 時間より十分短くする
UPLOAD_DEADLINE_SECONDS = 120
# DB 側の上限（ミリ秒）。処理期限内に収める
DB_STATEMENT_TIMEOUT_MS = 15_000
DB_LOCK_TIMEOUT_MS = 10_000

# テストで時刻を差し替えるための関数
monotonic = time.monotonic


def utcnow() -> datetime:
    return datetime.now(UTC)


def _limit_exceeded() -> ConflictError:
    return ConflictError(
        "アップロード済みの画像が多すぎます。出品に使用してから再度お試しください",
        code="upload_limit_exceeded",
    )


def _compensate(storage: ImageStorage, storage_key: str) -> None:
    """rollback が確実な場合だけ呼ぶ。失敗しても孤立オブジェクトとして回収されるので握りつぶす。"""
    try:
        storage.delete(storage_key)
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "Upload compensation failed: error_type=%s category=%s",
            type(e).__name__,
            classify_exception(e)["category"],
        )


def upload(db: Session, storage: ImageStorage, user: User, data: bytes) -> ImageUpload:
    processed = process_image(data)
    user_id = user.id  # rollback で ORM オブジェクトが失効しても再読み込みしない

    # 事前確認（ロックなし）: 無駄なアップロードを省くだけ。正しさは下のロック付きの確認で保証する
    if images_repo.count_active(db, user_id, utcnow()) >= MAX_ACTIVE_UPLOADS:
        raise _limit_exceeded()
    # 事前確認のトランザクションを閉じ、GCS へのアップロード中に DB のトランザクションを保持しない
    db.rollback()

    storage_key = f"images/{uuid.uuid4()}.{processed.extension}"
    started = monotonic()
    storage.upload(storage_key, processed.data, processed.content_type)  # 失敗 → 503

    try:
        images_repo.set_local_timeouts(db, DB_STATEMENT_TIMEOUT_MS, DB_LOCK_TIMEOUT_MS)
        images_repo.lock_user(db, user_id)
        now = utcnow()
        if images_repo.count_active(db, user_id, now) >= MAX_ACTIVE_UPLOADS:
            raise _limit_exceeded()
        record = images_repo.add(
            db,
            ImageUpload(
                id=uuid.uuid4(),
                uploader_id=user_id,
                storage_key=storage_key,
                content_type=processed.content_type,
                size_bytes=len(processed.data),
                created_at=now,
                expires_at=now + IMAGE_UPLOAD_TTL,
            ),
        )
        if monotonic() - started > UPLOAD_DEADLINE_SECONDS:
            logger.error("Image upload exceeded deadline before commit")
            raise StorageUnavailableError()
    except BaseException:
        db.rollback()
        _compensate(storage, storage_key)
        raise

    try:
        db.commit()
    except Exception as e:
        # commit の成否が不明。オブジェクトは削除せず、回収スクリプトに任せる
        logger.error(
            "Image upload commit failed (object kept for cleanup): error_type=%s category=%s",
            type(e).__name__,
            classify_exception(e)["category"],
        )
        raise
    return record
