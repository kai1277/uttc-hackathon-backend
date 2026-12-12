"""HTTP 応答のフレーミング・URL の検証（ML-00 の R1〜R3 と同等の規則。標準ライブラリのみ）.

メタデータ取得（manifest.py）とファイル取得（download.py）の双方で使う。
例外は固定コードのみを持ち、ヘッダー値・URL・本文を保持しない。
"""

from __future__ import annotations

import urllib.parse
from typing import Any

MAX_LENGTH_DIGITS = 18  # Content-Length の桁数上限（巨大整数の変換を避ける）
LENGTH = "length"
CHUNKED = "chunked"


class HttpSafetyError(Exception):
    """H_FRAMING / H_ENCODING / H_PARSER_STATE / H_URL のいずれか."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _get_all(headers: Any, name: str) -> list[str]:
    if headers is None:
        return []
    getter = getattr(headers, "get_all", None)
    if getter is not None:
        return [str(v) for v in (getter(name) or [])]
    value = headers.get(name) if hasattr(headers, "get") else None
    return [] if value is None else [str(value)]


def parse_body_framing(headers: Any) -> tuple[str, int | None]:
    """本文の終端の決め方を保守的に判定し、(LENGTH, n) または (CHUNKED, None) を返す.

    規則:
      - Transfer-Encoding と Content-Length の併存は拒否する。
      - Transfer-Encoding は単一ヘッダーで、値が http.client.HTTPResponse.begin() と同じ判定
        （``value.lower() == "chunked"``。前後の空白・タブは除去しない）で chunked となる場合のみ
        受理する（"chunked " / "chunked\\t" / gzip / "gzip, chunked" / 複数ヘッダーは拒否）。
      - Content-Length は全ヘッダー値をカンマで分割し、各要素が 1〜18 桁の ASCII 数字で、すべて
        同じ値の場合のみ受理する（"2, 2" は受理、"2, 9"・空要素・符号・空白のみは拒否）。
      - どちらもない応答（接続の切断で終端する応答）は、切り詰めと区別できないため拒否する。
    """
    lengths = _get_all(headers, "Content-Length")
    encodings = _get_all(headers, "Transfer-Encoding")
    if encodings:
        if lengths:
            raise HttpSafetyError("H_FRAMING")
        if len(encodings) != 1 or encodings[0].lower() != "chunked":
            raise HttpSafetyError("H_FRAMING")
        return CHUNKED, None
    if not lengths:
        raise HttpSafetyError("H_FRAMING")
    values = set()
    for raw in lengths:
        for part in raw.split(","):
            text = part.strip()
            if not (text.isascii() and text.isdigit() and len(text) <= MAX_LENGTH_DIGITS):
                raise HttpSafetyError("H_FRAMING")
            values.add(int(text))
    if len(values) != 1:
        raise HttpSafetyError("H_FRAMING")
    return LENGTH, values.pop()


def check_content_encoding(headers: Any) -> None:
    """Accept-Encoding: identity を要求しているため、identity 以外の Content-Encoding は拒否する."""
    for raw in _get_all(headers, "Content-Encoding"):
        for part in raw.split(","):
            if part.strip().lower() not in ("identity", ""):
                raise HttpSafetyError("H_ENCODING")


def check_parser_state(resp: Any, mode: str, length: int | None) -> None:
    """独自判定と、実際に本文を読む HTTP パーサーの状態が一致することを読む前に確認する."""
    parser_chunked = getattr(resp, "chunked", None)
    if not isinstance(parser_chunked, bool) or parser_chunked != (mode == CHUNKED):
        raise HttpSafetyError("H_PARSER_STATE")
    parser_length = getattr(resp, "length", None)
    if mode == LENGTH and parser_length is not None and parser_length != length:
        raise HttpSafetyError("H_PARSER_STATE")


def check_response_framing(resp: Any) -> tuple[str, int | None]:
    headers = getattr(resp, "headers", None)
    mode, length = parse_body_framing(headers)
    check_content_encoding(headers)
    check_parser_state(resp, mode, length)
    return mode, length


def validate_https_url(
    url: str, hosts: tuple[str, ...], suffixes: tuple[str, ...] = ()
) -> urllib.parse.SplitResult:
    """https・許可ホスト・既定ポートのみ。URL 内認証情報・フラグメント・制御文字は拒否する."""
    if not isinstance(url, str) or not url.isascii() or any(c <= " " or c == "\x7f" for c in url):
        raise HttpSafetyError("H_URL")
    if "\\" in url:
        raise HttpSafetyError("H_URL")
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        raise HttpSafetyError("H_URL") from None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or "@" in parts.netloc
        or parts.username is not None
        or parts.password is not None
        or port not in (None, 443)
        or parts.fragment
        or not host
        or not (host in hosts or any(host.endswith(s) for s in suffixes))
    ):
        raise HttpSafetyError("H_URL")
    return parts
