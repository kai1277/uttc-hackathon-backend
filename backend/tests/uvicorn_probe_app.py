"""tests/test_uvicorn_logging.py が別プロセスの uvicorn で起動するアプリ（テスト専用）。"""

import os

from fastapi.responses import StreamingResponse

from app.main import create_app
from app.safe_logging import SafeExcInfoFilter, logger

SECRET = os.environ.get("PROBE_SECRET", "SYNTH-SECRET-probe")

app = create_app()


@app.get("/probe/boom")
def boom() -> dict:
    raise RuntimeError(f"db password={SECRET}")


@app.get("/probe/stream")
def stream() -> StreamingResponse:
    def body():
        yield b"first-chunk\n"
        raise RuntimeError(f"stream failed: {SECRET}")

    return StreamingResponse(body(), media_type="text/plain")


async def escaping_app(scope, receive, send):
    """ミドルウェアを通らず例外が uvicorn まで届くケース（ログフィルターの多層防御の確認用）。"""
    if scope["type"] == "http":
        raise RuntimeError(f"escaped: {SECRET}")


if os.environ.get("PROBE_REMOVE_FILTER") == "1":
    # 対照実験: 保護がないと uvicorn が秘密値を再ログすることを確認する
    for f in [f for f in logger.filters if isinstance(f, SafeExcInfoFilter)]:
        logger.removeFilter(f)
