"""AI の利用履歴（ai_usage_events）の DB アクセス。commit しない（境界は services.ai_quota）。"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.models import AiUsageEvent

# AI の利用枠の確保で使う、トランザクションレベルの advisory lock のキー（全インスタンス共通）。
# 値は ASCII の "AI_QUOTA"（0x41495F51554F5441）。他の用途の advisory lock と重複させないこと
AI_QUOTA_LOCK_KEY = 0x41495F51554F5441
# ロック待ちの上限。超えると LockNotAvailable（OperationalError）で失敗し、Gemini は呼ばない
AI_QUOTA_LOCK_TIMEOUT = "5s"


def _is_postgresql(db: Session) -> bool:
    return db.get_bind().dialect.name == "postgresql"


def lock_quota(db: Session) -> None:
    """AI の利用枠の排他ロックを取得する（トランザクションの最初の文として呼ぶ）。

    - 分離レベルを READ COMMITTED に固定する。READ COMMITTED では文ごとに新しいスナップショットを
      取るので、ロック取得後の SELECT は、直前にロックを持っていたトランザクションの commit 結果を
      必ず参照する（PostgreSQL は commit を可視にしてからロックを解放する）。サーバー既定の
      default_transaction_isolation が変更されていても影響を受けない。
    - ロックは commit / rollback で自動的に解放される（pg_advisory_xact_lock）。

    PostgreSQL 以外（テスト用の SQLite）ではロックを取らない。SQLite のテストは単一スレッドで、
    同時実行の検証は実 PostgreSQL（tests/test_ai_quota_postgres.py）で行う。
    """
    if not _is_postgresql(db):
        return
    # SET TRANSACTION はトランザクションの最初の文でなければエラーになる（取り違えの検出も兼ねる）
    db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
    db.execute(text(f"SET LOCAL lock_timeout = '{AI_QUOTA_LOCK_TIMEOUT}'"))
    db.execute(select(func.pg_advisory_xact_lock(AI_QUOTA_LOCK_KEY)))


def current_time(db: Session) -> datetime:
    """基準時刻（UTC）。ロック取得後に呼ぶ。

    PostgreSQL では clock_timestamp()。now() はトランザクション開始時刻なので、
    ロック待ちより前の時刻になり得る。
    全インスタンスで DB の時計を使うので、Cloud Run インスタンス間の時計のずれの影響を受けない。
    """
    if not _is_postgresql(db):
        return datetime.now(UTC)
    return _utc(db.execute(select(func.clock_timestamp())).scalar_one())


def count_since(db: Session, since: datetime, *, user_id: uuid.UUID | None = None) -> int:
    """since 以降（since を含む）の件数。user_id を省略するとサービス全体。"""
    stmt = select(func.count()).select_from(AiUsageEvent).where(AiUsageEvent.created_at >= since)
    if user_id is not None:
        stmt = stmt.where(AiUsageEvent.user_id == user_id)
    return db.execute(stmt).scalar_one()


def count_user_after(db: Session, user_id: uuid.UUID, after: datetime) -> int:
    """after より後（after を含まない）のユーザーの件数（直近 60 秒間の判定用）。"""
    stmt = (
        select(func.count())
        .select_from(AiUsageEvent)
        .where(AiUsageEvent.user_id == user_id, AiUsageEvent.created_at > after)
    )
    return db.execute(stmt).scalar_one()


def user_event_time_after(
    db: Session, user_id: uuid.UUID, after: datetime, offset: int
) -> datetime | None:
    """after より後のユーザーの利用のうち、古い順で offset 番目（0 始まり）の時刻。"""
    stmt = (
        select(AiUsageEvent.created_at)
        .where(AiUsageEvent.user_id == user_id, AiUsageEvent.created_at > after)
        .order_by(AiUsageEvent.created_at, AiUsageEvent.id)
        .offset(offset)
        .limit(1)
    )
    value = db.execute(stmt).scalar_one_or_none()
    return None if value is None else _utc(value)


def add(db: Session, user_id: uuid.UUID, created_at: datetime) -> AiUsageEvent:
    event = AiUsageEvent(user_id=user_id, created_at=created_at)
    db.add(event)
    db.flush()
    return event


def _utc(value: datetime) -> datetime:
    # SQLite はタイムゾーンを保存しない（値は常に UTC で書き込む）
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
