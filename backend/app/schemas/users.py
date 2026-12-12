"""ユーザー API のスキーマ（docs/openapi.yaml の UserCreate / UserUpdate / UserMe）。

公開ユーザー情報は app.schemas.common.UserPublic。firebase_uid はどのスキーマにも含めない。
"""

from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from app.schemas.common import UtcDatetime


def _strip(value: Any) -> Any:
    # str.strip() は全角スペース・タブ・改行も除去する。文字列以外はそのまま型検証に回す
    return value.strip() if isinstance(value, str) else value


DisplayName = Annotated[
    str,
    Field(min_length=1, max_length=50, description="前後の空白を除去して検証"),
    BeforeValidator(_strip),
]


class UserCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: DisplayName


def _drop_default(schema: dict[str, Any]) -> None:
    # 省略可能だが null は不可。OpenAPI に "default": null を出さない
    schema.pop("default", None)


class UserUpdate(BaseModel):
    """更新できるのは display_name だけ（id・firebase_uid などは extra="forbid" で 422）。

    省略は「変更しない」、null は 422。
    """

    model_config = ConfigDict(extra="forbid")

    display_name: DisplayName = Field(default=None, json_schema_extra=_drop_default)


class UserMe(BaseModel):
    """本人用のユーザー情報（firebase_uid を含めない）。"""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    display_name: str = Field(min_length=1, max_length=50)
    created_at: UtcDatetime
    updated_at: UtcDatetime
