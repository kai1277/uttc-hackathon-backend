"""画像アップロード API（I7。docs/api-contract.md §5 I7）。

リクエスト全体の上限（6 MiB）は、`Content-Length` を信用せず**受信中の実データ量**で判定する。
このルーターのルートは `_BodyLimitRoute` を使い、FastAPI が multipart を解析する（Starlette が
一時ファイルに書き込む）前の受信処理で累計バイト数を数え、上限を超えた時点で受信を打ち切って
413 `payload_too_large` を返す。共通基盤（main.py・middleware.py）は変更しない。
"""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, UploadFile, status
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException
from starlette.types import Message

from app.dependencies.auth import CurrentUser
from app.dependencies.db import DbSession
from app.integrations.storage import ImageStorageDep
from app.models.image_upload import IMAGE_MAX_BYTES
from app.schemas.errors import error_responses
from app.schemas.images import ImageUpload
from app.services import images as images_service
from app.services.image_processing import PayloadTooLargeError

# multipart 全体の上限（境界文字・ヘッダー分の余裕を含む）
MAX_REQUEST_BYTES = 6 * 1024 * 1024  # 6,291,456


def _too_large() -> HTTPException:
    # FastAPI の本文解析は HTTPException をそのまま再送出する（他の例外は 400 に変換される）。
    # 既存の例外ハンドラーが 413 → payload_too_large の共通形式に変換する
    return HTTPException(
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=PayloadTooLargeError.message
    )


class _BodyLimitRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def limited_handler(request: Request) -> Response:
            declared = request.headers.get("content-length")
            if declared is not None and declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
                raise _too_large()  # 本文を読む前に拒否する
            receive = request.receive
            received = 0

            async def counting_receive() -> Message:
                nonlocal received
                message = await receive()
                if message["type"] == "http.request":
                    received += len(message.get("body", b""))
                    if received > MAX_REQUEST_BYTES:
                        # Starlette の multipart パーサーに作成済みの一時ファイルを閉じさせる。
                        raise MultiPartException(PayloadTooLargeError.message)
                return message

            try:
                return await handler(Request(request.scope, counting_receive))
            except StarletteHTTPException as exc:
                # Request.form() が変換した 400 のうち、受信量超過だけを 413 に戻す。
                if received > MAX_REQUEST_BYTES:
                    raise _too_large() from exc
                raise

        return limited_handler


router = APIRouter(tags=["items"], route_class=_BodyLimitRoute)


@router.post(
    "/images",
    operation_id="upload_image",
    status_code=status.HTTP_201_CREATED,
    response_model=ImageUpload,
    responses=error_responses(401, 403, 409, 413, 415, 503),
)
def upload_image(
    file: UploadFile,
    user: CurrentUser,
    db: DbSession,
    storage: ImageStorageDep,
) -> ImageUpload:
    data = file.file.read(IMAGE_MAX_BYTES + 1)  # 上限 + 1 バイトまでしか読まない
    if len(data) > IMAGE_MAX_BYTES:
        raise PayloadTooLargeError()
    return ImageUpload.model_validate(images_service.upload(db, storage, user, data))
