"""未紐付け画像（image_uploads）の DB アクセス。commit しない（トランザクション境界は services）。

`DELETE … RETURNING` で行を実際に削除できたトランザクションだけが、その画像を紐付ける
または GCS から削除する権利を持つ（docs/database-schema.md §5.6）。
"""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, func, select, text, union_all
from sqlalchemy.orm import Session

from app.models import ImageUpload, ItemImage, User


def count_active(db: Session, uploader_id: UUID, now: datetime) -> int:
    """本人の有効な（期限内の）未紐付け画像の件数。"""
    query = select(func.count()).where(
        ImageUpload.uploader_id == uploader_id, ImageUpload.expires_at > now
    )
    return db.scalar(query) or 0


def lock_user(db: Session, user_id: UUID) -> None:
    """ユーザー単位のロック（users の FOR NO KEY UPDATE）。件数確認と INSERT を直列化する。"""
    db.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))


def set_local_timeouts(db: Session, statement_ms: int, lock_ms: int) -> None:
    """このトランザクションの文・ロック待ちのタイムアウト（PostgreSQL のみ。値は定数）。"""
    if db.get_bind().dialect.name != "postgresql":
        return
    db.execute(text(f"SET LOCAL statement_timeout = {int(statement_ms)}"))
    db.execute(text(f"SET LOCAL lock_timeout = {int(lock_ms)}"))


def add(db: Session, upload: ImageUpload) -> ImageUpload:
    db.add(upload)
    db.flush()
    return upload


def consume(
    db: Session, image_ids: Sequence[UUID], uploader_id: UUID, now: datetime
) -> dict[UUID, str]:
    """本人の有効な未紐付け画像を削除して処理権を取得する（id → storage_key）。

    存在しない・他人の・期限切れ・使用済みの ID は結果に含まれない（理由は区別しない）。
    RETURNING の順序は保証されないので dict で返す。
    """
    if not image_ids:
        return {}
    stmt = (
        delete(ImageUpload)
        .where(
            ImageUpload.id.in_(list(image_ids)),
            ImageUpload.uploader_id == uploader_id,
            ImageUpload.expires_at > now,
        )
        .returning(ImageUpload.id, ImageUpload.storage_key)
        .execution_options(synchronize_session=False)
    )
    return {row.id: row.storage_key for row in db.execute(stmt)}


def delete_expired(db: Session, before: datetime, limit: int) -> list[str]:
    """expires_at < before の未紐付け画像を最大 limit 件削除し、storage_key を返す（回収用）。"""
    ids = (
        select(ImageUpload.id)
        .where(ImageUpload.expires_at < before)
        .order_by(ImageUpload.expires_at)
        .limit(limit)
        .scalar_subquery()
    )
    stmt = (
        delete(ImageUpload)
        .where(ImageUpload.id.in_(ids), ImageUpload.expires_at < before)
        .returning(ImageUpload.storage_key)
        .execution_options(synchronize_session=False)
    )
    return list(db.scalars(stmt))


def count_expired(db: Session, before: datetime) -> int:
    return db.scalar(select(func.count()).where(ImageUpload.expires_at < before)) or 0


def referenced_keys(db: Session, keys: Sequence[str]) -> set[str]:
    """item_images・image_uploads のどちらかが参照している storage_key。

    1 つの SQL 文で両テーブルを確認する（同一スナップショット。image_uploads → item_images の
    移動の途中でも、どちらか一方に必ず見える。docs/database-schema.md §9.6）。
    """
    if not keys:
        return set()
    key_list = list(keys)
    query = union_all(
        select(ItemImage.storage_key.label("k")).where(ItemImage.storage_key.in_(key_list)),
        select(ImageUpload.storage_key.label("k")).where(ImageUpload.storage_key.in_(key_list)),
    )
    return {row[0] for row in db.execute(query)}
