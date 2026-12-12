"""画像アップロード API のスキーマ（docs/openapi.yaml の ImageUpload）。URL は含めない。"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.image_upload import IMAGE_MAX_BYTES
from app.schemas.common import UtcDatetime


class ImageUpload(BaseModel):
    """未紐付け画像。第三者に公開しないため URL を含めない（プレビューは FE 側）。"""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    content_type: Literal["image/jpeg", "image/png", "image/webp"]
    size_bytes: int = Field(ge=1, le=IMAGE_MAX_BYTES)
    created_at: UtcDatetime
    expires_at: UtcDatetime
