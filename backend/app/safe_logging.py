"""秘密情報をログに出さないための最小限の仕組み。

方針:
- 例外のメッセージ（str(exc)）や traceback の最終行には、SQL パラメーター・接続情報・
  上流 API のエラー本文・ユーザー入力が含まれ得る。これらはログに出さない。
- ログに出すのは「例外の型名・安全な分類・処理名・検証済みの上流ステータス・
  リクエスト ID・スタックの位置（ファイル名:行番号:関数名）」だけにする。
- アプリのログは `logger`（uvicorn.error。Cloud Run では stderr に出る）を使う。
  `logger.exception()` を呼んでしまっても、下の SafeExcInfoFilter が traceback を
  安全な要約に置き換える。uvicorn 自身が出す "Exception in ASGI application" も同様。
"""

import logging
import os
import re
import traceback
from typing import Any

logger = logging.getLogger("uvicorn.error")

_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_TRACE_ID = re.compile(r"^[0-9a-fA-F]{32}$")
_SQLSTATE = re.compile(r"^[0-9A-Z]{5}$")
_MAX_FRAMES = 8
# 上流（Google API）の status として記録してよい値。これ以外の文字列はログに出さない
_GOOGLE_RPC_STATUSES = frozenset({
    "OK", "CANCELLED", "UNKNOWN", "INVALID_ARGUMENT", "DEADLINE_EXCEEDED", "NOT_FOUND",
    "ALREADY_EXISTS", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "FAILED_PRECONDITION",
    "ABORTED", "OUT_OF_RANGE", "UNIMPLEMENTED", "INTERNAL", "UNAVAILABLE", "DATA_LOSS",
    "UNAUTHENTICATED",
})


def _safe_token(value: Any) -> str | None:
    if isinstance(value, str) and _SAFE_TOKEN.match(value):
        return value
    return None


def _safe_http_status(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
        return value
    return None


def classify_exception(exc: BaseException) -> dict[str, Any]:
    """例外から、ログに出してよい項目だけを取り出す。メッセージは含めない。"""
    fields: dict[str, Any] = {"error_type": type(exc).__name__, "category": "unexpected"}

    # SQLAlchemy の DB 例外: SQL・パラメーター・接続文字列は出さず、SQLSTATE だけ
    try:
        from sqlalchemy.exc import DBAPIError, SQLAlchemyError

        if isinstance(exc, SQLAlchemyError):
            fields["category"] = "database"
            if isinstance(exc, DBAPIError) and exc.orig is not None:
                fields["db_error_type"] = type(exc.orig).__name__
                sqlstate = getattr(exc.orig, "sqlstate", None)
                if isinstance(sqlstate, str) and _SQLSTATE.match(sqlstate):
                    fields["sqlstate"] = sqlstate
            return fields
    except ImportError:  # pragma: no cover
        pass

    # httpx のタイムアウト（google-genai の同期クライアントは httpx を使う）
    try:
        import httpx

        if isinstance(exc, httpx.TimeoutException):
            fields["category"] = "timeout"
            return fields
    except ImportError:  # pragma: no cover
        pass
    if isinstance(exc, TimeoutError):
        fields["category"] = "timeout"
        return fields

    # 上流 API の例外（google-genai の APIError など）: 検証済みのステータスだけ
    upstream_code = _safe_http_status(getattr(exc, "code", None))
    status = getattr(exc, "status", None)
    upstream_status = status if isinstance(status, str) and status in _GOOGLE_RPC_STATUSES else None
    if upstream_code is not None or upstream_status is not None:
        fields["category"] = "upstream"
        fields["upstream_code"] = upstream_code
        fields["upstream_status"] = upstream_status
    return fields


def stack_summary(exc: BaseException) -> str:
    """traceback の位置情報だけ（例外メッセージ・ローカル変数・ソース行は含めない）。"""
    frames = traceback.extract_tb(exc.__traceback__)[-_MAX_FRAMES:]
    parts = []
    for frame in frames:
        path = frame.filename.replace(os.sep, "/").split("/")
        parts.append(f"{'/'.join(path[-2:])}:{frame.lineno}:{frame.name}")
    return " > ".join(parts) or "-"


def _unwrap_group(exc: BaseException) -> BaseException:
    """anyio などが包んだ 1 要素の ExceptionGroup は中身の例外で記録する。"""
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return exc


def exception_summary(exc: BaseException) -> str:
    exc = _unwrap_group(exc)
    fields = classify_exception(exc)
    text = " ".join(f"{k}={v}" for k, v in fields.items() if v is not None)
    return f"{text} stack={stack_summary(exc)}"


def request_id_from_headers(headers: dict[str, str]) -> str | None:
    """Cloud Run の X-Cloud-Trace-Context（または X-Request-ID）から安全な ID だけを返す。"""
    trace = headers.get("x-cloud-trace-context", "").split("/", 1)[0]
    if _TRACE_ID.match(trace):
        return trace
    return _safe_token(headers.get("x-request-id"))


class SafeExcInfoFilter(logging.Filter):
    """exc_info 付きのログレコードから traceback（例外メッセージを含む）を取り除き、
    安全な要約に置き換える。ログ自体は止めない。"""

    def filter(self, record: logging.LogRecord) -> bool:
        exc_info = record.exc_info
        if exc_info and exc_info[1] is not None:
            try:
                message = record.getMessage().rstrip()
            except Exception:  # noqa: BLE001  書式エラーでもログ出力自体は止めない
                message = str(record.msg)
            record.msg = f"{message} | {exception_summary(exc_info[1])}"
            record.args = None
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


def install_safe_log_filter() -> None:
    """uvicorn.error ロガーに SafeExcInfoFilter を 1 度だけ取り付ける。"""
    if not any(isinstance(f, SafeExcInfoFilter) for f in logger.filters):
        logger.addFilter(SafeExcInfoFilter())
