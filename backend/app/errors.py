"""業務 API の共通例外と例外ハンドラー。

エラーレスポンスの形式は app/schemas/errors.py を参照（ヘルスチェック API は対象外）。

**AppError の message と details は、そのまま公開レスポンスになる。**
画面に表示してよい内容だけを渡し、例外メッセージ・SQL・接続情報・上流 API の
エラー本文・トークン・ユーザーの入力値などの内部診断情報は絶対に渡さないこと。
診断情報が必要なら app.safe_logging の方針に従ってログに出す。
"""

import collections.abc
import types
from typing import Annotated, Any, Union, get_args, get_origin

from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.safe_logging import logger
from app.schemas.errors import (
    CommonValidationErrorBody,
    CommonValidationErrorItem,
    CommonValidationErrorResponse,
    error_json_response,
)


class AppError(Exception):
    """業務エラーの基底クラス。services 層などで raise すると共通形式のレスポンスになる。

    message / details は公開データ（上記の注意を参照）。
    """

    status_code: int = status.HTTP_400_BAD_REQUEST
    code: str = "bad_request"
    message: str = "リクエストが不正です"
    # レスポンスに付けるヘッダー（例: 429 の Retry-After）。公開してよい値だけを入れる
    headers: dict[str, str] | None = None

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        details: list[Any] | dict[str, Any] | None = None,
    ) -> None:
        self.message = message or self.message
        self.code = code or self.code
        self.details = details
        super().__init__(self.message)


class BadRequestError(AppError):
    pass


class UnauthorizedError(AppError):
    status_code = status.HTTP_401_UNAUTHORIZED
    code = "unauthorized"
    message = "認証が必要です"


class ForbiddenError(AppError):
    status_code = status.HTTP_403_FORBIDDEN
    code = "forbidden"
    message = "この操作を行う権限がありません"


class NotFoundError(AppError):
    status_code = status.HTTP_404_NOT_FOUND
    code = "not_found"
    message = "対象が見つかりません"


class ConflictError(AppError):
    status_code = status.HTTP_409_CONFLICT
    code = "conflict"
    message = "現在の状態ではこの操作を行えません"


class ServiceUnavailableError(AppError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "service_unavailable"
    message = "現在サービスを利用できません。時間をおいて再度お試しください"


# ---------------------------------------------------------------------------
# HTTPException
# ---------------------------------------------------------------------------

_HTTP_4XX_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    429: "too_many_requests",
}

# 5xx の detail は内部情報を含み得るので公開せず、固定の code / message に置き換える
_HTTP_5XX = {
    500: ("internal_error", "サーバー内部でエラーが発生しました"),
    501: ("not_implemented", "この機能は利用できません"),
    502: ("bad_gateway", "外部サービスとの通信でエラーが発生しました"),
    503: ("service_unavailable", "現在サービスを利用できません。時間をおいて再度お試しください"),
    504: ("gateway_timeout", "外部サービスの応答がタイムアウトしました"),
}
_HTTP_5XX_DEFAULT = ("server_error", "サーバーでエラーが発生しました")


async def _app_error_handler(_: Request, exc: AppError) -> JSONResponse:
    return error_json_response(
        exc.status_code,
        exc.code,
        exc.message,
        jsonable_encoder(exc.details),
        headers=exc.headers,
    )


async def _http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    headers = getattr(exc, "headers", None)  # WWW-Authenticate / Allow などは維持する
    if exc.status_code >= 500:
        code, message = _HTTP_5XX.get(exc.status_code, _HTTP_5XX_DEFAULT)
        route = request.scope.get("route")
        logger.error(
            "HTTPException 5xx: status=%s method=%s route=%s",
            exc.status_code,
            request.method,
            getattr(route, "path", "unmatched"),
        )
        return error_json_response(exc.status_code, code, message, headers=headers)
    code = _HTTP_4XX_CODES.get(exc.status_code, "http_error")
    message = exc.detail if isinstance(exc.detail, str) else code
    return error_json_response(exc.status_code, code, message, headers=headers)


# ---------------------------------------------------------------------------
# 422: 入力値・入力由来のキー・Pydantic の msg / ctx / input は公開しない
# ---------------------------------------------------------------------------

_VALIDATION_MESSAGES = {
    "missing": "必須項目です",
    "extra_forbidden": "許可されていない項目です",
    "string_type": "文字列で入力してください",
    "string_too_short": "文字数が足りません",
    "string_too_long": "文字数が多すぎます",
    "string_pattern_mismatch": "形式が正しくありません",
    "int_type": "整数で入力してください",
    "int_parsing": "整数で入力してください",
    "int_from_float": "整数で入力してください",
    "float_type": "数値で入力してください",
    "float_parsing": "数値で入力してください",
    "decimal_parsing": "数値で入力してください",
    "bool_type": "真偽値で入力してください",
    "bool_parsing": "真偽値で入力してください",
    "greater_than": "値が小さすぎます",
    "greater_than_equal": "値が小さすぎます",
    "less_than": "値が大きすぎます",
    "less_than_equal": "値が大きすぎます",
    "multiple_of": "値が正しくありません",
    "too_short": "要素数が足りません",
    "too_long": "要素数が多すぎます",
    "list_type": "配列で入力してください",
    "dict_type": "オブジェクトで入力してください",
    "model_type": "オブジェクトで入力してください",
    "model_attributes_type": "オブジェクトで入力してください",
    "enum": "選択肢から選んでください",
    "literal_error": "選択肢から選んでください",
    "date_parsing": "日付の形式が正しくありません",
    "date_from_datetime_parsing": "日付の形式が正しくありません",
    "datetime_parsing": "日時の形式が正しくありません",
    "datetime_from_date_parsing": "日時の形式が正しくありません",
    "uuid_parsing": "UUID の形式が正しくありません",
    "uuid_type": "UUID の形式が正しくありません",
    "url_parsing": "URL の形式が正しくありません",
    "url_type": "URL の形式が正しくありません",
    "value_error": "入力値が正しくありません",
    "assertion_error": "入力値が正しくありません",
    "json_invalid": "JSON の形式が正しくありません",
    "json_type": "JSON の形式が正しくありません",
}
_UNKNOWN_VALIDATION = ("invalid_value", "入力値が正しくありません")
_LOC_SOURCES = {"body", "query", "path", "header", "cookie"}
_MAX_PUBLIC_INDEX = 10_000


_SEQUENCE_ORIGINS = {list, set, frozenset, collections.abc.Sequence}
_ROUTE_CACHE_ATTR = "_validation_loc_roots"


def _unwrap(annotation: Any) -> Any:
    """Annotated / Optional を外す。複数の型の Union は位置を判断できないので None を返す。"""
    while True:
        origin = get_origin(annotation)
        if origin is Annotated:
            annotation = get_args(annotation)[0]
        elif origin in (Union, types.UnionType):
            args = [a for a in get_args(annotation) if a is not type(None)]
            if len(args) != 1:
                return None
            annotation = args[0]
        else:
            return annotation


def _model_field(model: type[BaseModel], key: str) -> Any:
    for name, field in model.model_fields.items():
        if key == name or key in (field.alias, field.validation_alias):
            return field
    return None


def _walk_loc(annotation: Any, parts: list[Any], safe: list[str | int]) -> None:
    """型注釈をたどり、スキーマで定義された位置だけを safe に追加する。

    Pydantic モデルのフィールドと、要素型が 1 つのシーケンスのインデックスだけを進む。
    dict などの動的な位置・複数型の Union・不明な要素に来たら、その手前で打ち切る。
    """
    for part in parts:
        annotation = _unwrap(annotation)
        if annotation is None:
            return
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            field = _model_field(annotation, part) if isinstance(part, str) else None
            if field is None:
                return
            safe.append(part)
            annotation = field.annotation
            continue
        origin, args = get_origin(annotation), get_args(annotation)
        is_index = isinstance(part, int) and not isinstance(part, bool)
        if is_index and 0 <= part < _MAX_PUBLIC_INDEX:
            if origin in _SEQUENCE_ORIGINS and len(args) == 1:
                safe.append(part)
                annotation = args[0]
                continue
            if origin is tuple and len(args) == 2 and args[1] is Ellipsis:
                safe.append(part)
                annotation = args[0]
                continue
        return


def _loc_roots(route: Any) -> dict[str, Any]:
    """loc の起点（body / query / ...）ごとの型注釈。ルートオブジェクトにキャッシュする
    （APIRoute はハッシュ不可なので lru_cache は使えない）。"""
    cached = getattr(route, _ROUTE_CACHE_ATTR, None)
    if cached is not None:
        return cached
    from fastapi.dependencies.utils import get_flat_dependant

    roots: dict[str, Any] = {"body": None}
    body_field = getattr(route, "body_field", None)
    if body_field is not None:
        roots["body"] = body_field.field_info.annotation
    dependant = getattr(route, "dependant", None)
    if dependant is not None:
        flat = get_flat_dependant(dependant)
        for source, params in (
            ("path", flat.path_params),
            ("query", flat.query_params),
            ("header", flat.header_params),
            ("cookie", flat.cookie_params),
        ):
            roots[source] = {
                key: param.field_info.annotation
                for param in params
                for key in (param.name, param.alias)
            }
    try:
        setattr(route, _ROUTE_CACHE_ATTR, roots)
    except AttributeError:  # pragma: no cover
        pass
    return roots


def _safe_loc(loc: Any, route: Any) -> list[str | int]:
    """公開してよいと確認できる位置だけを残す。判断できなければ詳細な位置を省略する。"""
    parts = list(loc) if isinstance(loc, list | tuple) else []
    if not parts or parts[0] not in _LOC_SOURCES:
        return []
    source, rest = parts[0], parts[1:]
    safe: list[str | int] = [source]
    if route is None or not rest:
        return safe
    roots = _loc_roots(route)
    if source == "body":
        if roots["body"] is not None:
            _walk_loc(roots["body"], rest, safe)
        return safe
    params = roots.get(source) or {}
    if isinstance(rest[0], str) and rest[0] in params:
        safe.append(rest[0])
        _walk_loc(params[rest[0]], rest[1:], safe)
    return safe


def sanitize_validation_errors(errors: Any, route: Any = None) -> list[CommonValidationErrorItem]:
    items = []
    for err in errors if isinstance(errors, list | tuple) else []:
        err_type = err.get("type") if isinstance(err, dict) else None
        if isinstance(err_type, str) and err_type in _VALIDATION_MESSAGES:
            safe_type, msg = err_type, _VALIDATION_MESSAGES[err_type]
        else:
            safe_type, msg = _UNKNOWN_VALIDATION
        loc = err.get("loc") if isinstance(err, dict) else None
        items.append(CommonValidationErrorItem(loc=_safe_loc(loc, route), type=safe_type, msg=msg))
    return items


async def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    details = sanitize_validation_errors(exc.errors(), request.scope.get("route"))
    body = CommonValidationErrorResponse(
        error=CommonValidationErrorBody(message="入力内容に誤りがあります", details=details)
    )
    return JSONResponse(
        body.model_dump(mode="json"), status_code=status.HTTP_422_UNPROCESSABLE_ENTITY
    )


def register_exception_handlers(app: FastAPI) -> None:
    """AppError / HTTPException / 422 のハンドラー。

    想定外の例外は app.middleware.UnhandledExceptionMiddleware が 500 に変換する
    （CORS の内側で処理するため、ここでは Exception のハンドラーを登録しない）。
    """
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
