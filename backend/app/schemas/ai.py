"""M1 商品説明文の生成（AI-01）のリクエスト / レスポンス（docs/openapi.yaml、【暫定】）。"""

from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from app.models.enums import ItemCondition

DESCRIPTION_MAX_LENGTH = 2000


def _strip(value: object) -> object:
    # 前後の空白（全角スペース・タブを含む）を除去してから長さを検証する（api-contract §1.1）
    return value.strip() if isinstance(value, str) else value


class AiDescriptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, BeforeValidator(_strip), Field(min_length=1, max_length=100)]
    category_id: UUID | None = None
    brand: Annotated[str, BeforeValidator(_strip), Field(max_length=100)] | None = None
    condition: ItemCondition | None = None
    notes: Annotated[str, BeforeValidator(_strip), Field(max_length=500)] | None = Field(
        None, description="出品者のメモ・特徴"
    )


class AiDescriptionResponse(BaseModel):
    description: str = Field(max_length=DESCRIPTION_MAX_LENGTH)
