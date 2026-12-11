"""共通エラーレスポンスのモデル（実際のレスポンスと OpenAPI の両方で使う）。

    {"error": {"code": "not_found", "message": "商品が見つかりません", "details": null}}

- error.code: 機械可読な snake_case の文字列。フロントエンドはこれで分岐する（必須）
- error.message: 画面に表示してよい文言（必須）
- error.details: 補足情報。キーは常に存在し、値は配列・オブジェクト・null のいずれか
  （必須・null 可）
  - 422（validation_error）では CommonValidationErrorItem の配列（null にならない）

ルーターで 422 以外のエラーを OpenAPI に載せるときは `error_responses(404, 409)` を使う:

    @router.get("/{item_id}", responses=error_responses(404))
"""

from typing import Any, Literal

from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field


class CommonValidationErrorItem(BaseModel):
    loc: list[str | int] = Field(
        description="エラー位置。先頭は body / query / path / header / cookie。"
        "公開してよいと確認できたスキーマ上のフィールド名と配列インデックスのみを含む"
    )
    type: str = Field(description="エラー種別（例: missing, int_parsing, invalid_value）")
    msg: str = Field(description="エラー種別に対応する固定メッセージ（入力値は含まない）")


class CommonErrorBody(BaseModel):
    code: str
    message: str
    details: list[Any] | dict[str, Any] | None


class CommonErrorResponse(BaseModel):
    error: CommonErrorBody


class CommonValidationErrorBody(CommonErrorBody):
    # レスポンスでは code が常に含まれるので、OpenAPI でも必須として出す
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    code: Literal["validation_error"] = "validation_error"
    details: list[CommonValidationErrorItem]


class CommonValidationErrorResponse(BaseModel):
    error: CommonValidationErrorBody


_DESCRIPTIONS = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    409: "Conflict",
    500: "Internal Server Error",
    503: "Service Unavailable",
}


def error_responses(*status_codes: int) -> dict[int | str, dict[str, Any]]:
    """ルーターの `responses=` に渡す、共通エラーモデルの OpenAPI 定義。"""
    return {
        code: {"model": CommonErrorResponse, "description": _DESCRIPTIONS.get(code, "Error")}
        for code in status_codes
    }


def error_json_response(
    status_code: int,
    code: str,
    message: str,
    details: list[Any] | dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = CommonErrorResponse(error=CommonErrorBody(code=code, message=message, details=details))
    return JSONResponse(body.model_dump(mode="json"), status_code=status_code, headers=headers)


INTERNAL_ERROR_MESSAGE = "サーバー内部でエラーが発生しました"


def internal_error_response() -> JSONResponse:
    return error_json_response(500, "internal_error", INTERNAL_ERROR_MESSAGE)
