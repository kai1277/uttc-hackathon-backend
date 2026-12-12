"""AI API（M1。docs/api-contract.md §7）。M2（価格予測）・M3（類似商品）は別タスク。"""

from fastapi import APIRouter

from app.dependencies.auth import CurrentUser
from app.dependencies.db import DbSession
from app.integrations.gemini import GeminiDep
from app.schemas.ai import AiDescriptionRequest, AiDescriptionResponse
from app.schemas.errors import error_responses
from app.services import ai_description

router = APIRouter(prefix="/ai", tags=["ai"])

_DESCRIPTION_RESPONSES = error_responses(400, 401, 403, 429, 503)
_DESCRIPTION_RESPONSES[429] = {
    **_DESCRIPTION_RESPONSES[429],
    "description": "rate_limit_exceeded（AI の利用回数の上限）",
    "headers": {
        "Retry-After": {
            "description": "該当するすべての上限が解除されるまでの秒数",
            "schema": {"type": "integer", "minimum": 1},
        }
    },
}


@router.post(
    "/description",
    operation_id="generate_item_description",
    response_model=AiDescriptionResponse,
    responses=_DESCRIPTION_RESPONSES,
)
def generate_item_description(
    body: AiDescriptionRequest, user: CurrentUser, db: DbSession, gemini: GeminiDep
) -> AiDescriptionResponse:
    return ai_description.generate_for_user(db, gemini, user.id, body)
