"""ユーザー API（U1〜U4。docs/api-contract.md §4）。

U5（GET /api/users/{user_id}/items）は BE-03 の担当。
"""

from uuid import UUID

from fastapi import APIRouter, Response, status

from app.dependencies.auth import CurrentUser, FirebaseUid
from app.dependencies.db import DbSession
from app.schemas.common import UserPublic
from app.schemas.errors import error_responses
from app.schemas.users import UserCreate, UserMe, UserUpdate
from app.services import users as users_service

router = APIRouter(tags=["users"])


@router.post(
    "/users",
    operation_id="create_user",
    status_code=status.HTTP_201_CREATED,
    response_model=UserMe,
    responses={
        201: {"headers": {"Location": {"description": "/api/me", "schema": {"type": "string"}}}},
        **error_responses(401, 409, 503),
    },
)
def create_user(body: UserCreate, uid: FirebaseUid, db: DbSession, response: Response) -> UserMe:
    user = users_service.register(db, uid, body.display_name)
    response.headers["Location"] = "/api/me"
    return UserMe.model_validate(user)


@router.get(
    "/me",
    operation_id="get_me",
    response_model=UserMe,
    responses=error_responses(401, 403, 503),
)
def get_me(user: CurrentUser) -> UserMe:
    return UserMe.model_validate(user)


@router.patch(
    "/me",
    operation_id="update_me",
    response_model=UserMe,
    responses=error_responses(401, 403, 503),
)
def update_me(body: UserUpdate, user: CurrentUser, db: DbSession) -> UserMe:
    return UserMe.model_validate(users_service.update_me(db, user, body))


@router.get(
    "/users/{user_id}",
    operation_id="get_user",
    response_model=UserPublic,
    responses=error_responses(404, 503),
)
def get_user(user_id: UUID, db: DbSession) -> UserPublic:
    return UserPublic.model_validate(users_service.get_public_profile(db, user_id))
