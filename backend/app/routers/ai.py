"""AI API（M1。docs/api-contract.md §7）。M2（価格予測）・M3（類似商品）は別タスク。"""

from fastapi import APIRouter

from app.dependencies.auth import CurrentUser
from app.dependencies.db import DbSession
from app.integrations.gemini import GeminiDep
from app.schemas.ai import AiDescriptionRequest, AiDescriptionResponse
from app.schemas.errors import error_responses
from app.services import ai_description

router = APIRouter(prefix="/ai", tags=["ai"])


@router.post(
    "/description",
    operation_id="generate_item_description",
    response_model=AiDescriptionResponse,
    responses=error_responses(400, 401, 403, 503),
)
def generate_item_description(
    body: AiDescriptionRequest, _user: CurrentUser, db: DbSession, gemini: GeminiDep
) -> AiDescriptionResponse:
    category_name = ai_description.resolve_category_name(db, body.category_id)
    return ai_description.generate_description(gemini, body, category_name=category_name)
