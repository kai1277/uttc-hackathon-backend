"""ASGI ミドルウェア。

配信される ASGI アプリの構成（外側 → 内側）:

    ServerErrorMiddleware（Starlette 標準。ここまで例外が来ることは通常ない）
    └ CORSMiddleware（200〜500 のすべてのレスポンスに CORS ヘッダーを付ける）
      └ UnhandledExceptionMiddleware（想定外の例外を安全な 500 に変換し、再送出しない）
        └ ExceptionMiddleware（AppError / HTTPException / 422 を共通形式に変換）
          └ ルーター
"""

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.safe_logging import exception_summary, logger, request_id_from_headers
from app.schemas.errors import internal_error_response


class UnhandledExceptionMiddleware:
    """ルーターや例外ハンドラーから漏れた例外を捕捉する。

    - レスポンス開始前: 安全な固定メッセージの 500（共通エラー形式）を返す。
    - レスポンス開始後（ストリーミング中など）: 二重レスポンスは送らず、ログだけ出して終了する。
    - いずれも例外を再送出しないので、uvicorn が例外メッセージ付きで再ログすることはない。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:  # noqa: BLE001
            route = scope.get("route")
            headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
            logger.error(
                "Unhandled exception: method=%s route=%s request_id=%s response_started=%s %s",
                scope.get("method"),
                getattr(route, "path", "unmatched"),
                request_id_from_headers(headers),
                response_started,
                exception_summary(exc),
            )
            if not response_started:
                await internal_error_response()(scope, receive, send)
