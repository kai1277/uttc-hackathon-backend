"""ユーザー管理のユースケース（U1〜U4）。commit はここで行う。"""

from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.errors import ConflictError, NotFoundError
from app.models import User
from app.repositories import users as users_repo
from app.schemas.users import UserUpdate

FIREBASE_UID_UNIQUE = "uq_users_firebase_uid"


def _is_firebase_uid_conflict(exc: IntegrityError) -> bool:
    """users.firebase_uid の UNIQUE 違反か（それ以外の制約違反は 409 にしない）。"""
    orig = exc.orig
    diag = getattr(orig, "diag", None)
    if diag is not None:  # psycopg（PostgreSQL）
        return getattr(diag, "constraint_name", None) == FIREBASE_UID_UNIQUE
    # SQLite（テスト用）は制約名を返さないので、違反した列で判定する
    return "users.firebase_uid" in str(orig)


def register(db: Session, firebase_uid: str, display_name: str) -> User:
    """検証済みの uid でユーザーを作成する。登録済みなら 409 user_already_exists。

    事前の存在確認はせず、DB の UNIQUE 制約で重複を防ぐ（同時登録でも 1 件だけ作成される）。
    """
    user = User(firebase_uid=firebase_uid, display_name=display_name)
    try:
        users_repo.add(db, user)
        db.commit()
    except IntegrityError as e:
        db.rollback()
        if _is_firebase_uid_conflict(e):
            raise ConflictError(
                "このアカウントは既に登録されています", code="user_already_exists"
            ) from None
        raise
    db.refresh(user)  # server_default の created_at / updated_at を読み込む
    return user


def update_me(db: Session, user: User, data: UserUpdate) -> User:
    """本人のプロフィールを更新する。指定されたフィールドだけを変更し、{} は何もしない。"""
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        return user
    for field, value in changes.items():
        setattr(user, field, value)
    db.commit()
    db.refresh(user)  # onupdate の updated_at を読み込む
    return user


def get_public_profile(db: Session, user_id: UUID) -> User:
    user = users_repo.get_by_id(db, user_id)
    if user is None:
        raise NotFoundError()
    return user
