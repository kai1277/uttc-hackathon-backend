"""ユーザーの DB アクセス。commit しない（トランザクション境界は services）。"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import User


def get_by_firebase_uid(db: Session, firebase_uid: str) -> User | None:
    return db.scalars(select(User).where(User.firebase_uid == firebase_uid)).one_or_none()


def get_by_id(db: Session, user_id: UUID) -> User | None:
    return db.get(User, user_id)


def add(db: Session, user: User) -> User:
    """INSERT を発行する（flush）。一意制約違反はここで IntegrityError になる。"""
    db.add(user)
    db.flush()
    return user
