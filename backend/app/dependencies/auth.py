"""認証・認可の依存関数（docs/architecture.md §4.1、docs/api-contract.md §1.2・§1.3）。

| 依存 | x-auth | ヘッダーなし | 不正・期限切れ | 有効・未登録 | 有効・登録済み |
| --- | --- | --- | --- | --- | --- |
| （何も付けない） | none | 匿名 | ヘッダーを無視 | — | — |
| `OptionalCurrentUser` | optional | `None` | 401 | 403 `user_not_registered` | `User` |
| `CurrentUser` | required | 401 | 401 | 403 `user_not_registered` | `User` |
| `FirebaseUid` | registration（U1 専用） | 401 | 401 | uid | uid |

認証基盤の障害はいずれも 503 `auth_unavailable`。
ユーザーの識別には検証済みトークンの uid だけを使う。

使い方:

    @router.get("/...")
    def endpoint(user: CurrentUser, db: DbSession) -> ...:

テストでは Firebase を呼ばず、`app.dependency_overrides[get_current_user] = lambda: user`
（任意認証は get_optional_current_user）で差し替える。
"""

from typing import Annotated

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPBearer

from app.dependencies.db import DbSession
from app.errors import ForbiddenError
from app.integrations import firebase
from app.models import User
from app.repositories import users as users_repo
from app.safe_logging import logger

# OpenAPI の securitySchemes（firebaseBearer）を出すためだけに使う。
# 実際のヘッダーの解析は _read_bearer_token で行う（ヘッダーの有無そのものを区別するため）
_bearer_scheme = HTTPBearer(
    scheme_name="firebaseBearer",
    bearerFormat="JWT",
    description="Firebase Authentication の ID トークン",
    auto_error=False,
)

WWW_AUTHENTICATE_MISSING = 'Bearer realm="api"'
WWW_AUTHENTICATE_INVALID = 'Bearer realm="api", error="invalid_token"'
MESSAGE_MISSING = "認証が必要です"
MESSAGE_INVALID = "認証情報が無効です。再度ログインしてください"
# Firebase の ID トークンは通常 1〜2 KB。これを超える値は検証せずに不正として扱う
_MAX_TOKEN_LENGTH = 8192


def _unauthorized(category: str) -> HTTPException:
    logger.info("Authentication rejected: category=%s", category)
    if category == "missing":
        return HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail=MESSAGE_MISSING,
            headers={"WWW-Authenticate": WWW_AUTHENTICATE_MISSING},
        )
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        detail=MESSAGE_INVALID,
        headers={"WWW-Authenticate": WWW_AUTHENTICATE_INVALID},
    )


def _read_bearer_token(request: Request) -> str | None:
    """Authorization ヘッダーからトークンを取り出す。ヘッダーがなければ None。

    ヘッダーはあるが Bearer 以外の方式・トークンが空・複数指定などは 401（malformed）。
    """
    values = request.headers.getlist("authorization")
    if not values:
        return None
    if len(values) != 1:
        raise _unauthorized("malformed")
    scheme, _, token = values[0].strip().partition(" ")
    token = token.strip()
    if (
        scheme.lower() != "bearer"
        or not token
        or len(token) > _MAX_TOKEN_LENGTH
        or any(c.isspace() for c in token)
    ):
        raise _unauthorized("malformed")
    return token


def _verify(token: str) -> str:
    try:
        return firebase.verify_id_token(token)
    except firebase.InvalidTokenError as e:
        raise _unauthorized(e.category) from None


def _registered_user(db: DbSession, uid: str) -> User:
    user = users_repo.get_by_firebase_uid(db, uid)
    if user is None:
        raise ForbiddenError("ユーザー登録が必要です", code="user_not_registered")
    return user


def get_firebase_uid(request: Request, _: Annotated[object, Security(_bearer_scheme)]) -> str:
    """有効なトークンの uid（users 未登録でも可）。U1（ユーザー登録）専用。"""
    token = _read_bearer_token(request)
    if token is None:
        raise _unauthorized("missing")
    return _verify(token)


FirebaseUid = Annotated[str, Depends(get_firebase_uid)]


def get_current_user(uid: FirebaseUid, db: DbSession) -> User:
    """登録済みユーザー（必須認証）。未登録は 403 user_not_registered。"""
    return _registered_user(db, uid)


CurrentUser = Annotated[User, Depends(get_current_user)]


def get_optional_current_user(
    request: Request,
    _: Annotated[object, Security(_bearer_scheme)],
    db: DbSession,
) -> User | None:
    """任意認証。ヘッダーなしは匿名（None）。ヘッダーがあり不正なら 401、有効だが未登録なら 403。"""
    token = _read_bearer_token(request)
    if token is None:
        return None
    return _registered_user(db, _verify(token))


OptionalCurrentUser = Annotated[User | None, Depends(get_optional_current_user)]
