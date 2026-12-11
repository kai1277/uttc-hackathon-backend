"""実際の uvicorn 起動経路（別プロセス・既定のログ設定）で、例外の秘密値が
レスポンスにも uvicorn.error のログ（stderr）にも出ないこと（BE01-02）。

外部には接続しない（127.0.0.1 の空きポートのみ使用）。
"""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

BACKEND = Path(__file__).resolve().parents[1]
SECRET = "SYNTH-SECRET-uvicorn-0b5e55ed"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_uvicorn(target: str, requests: list[str], extra_env: dict | None = None):
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DATABASE_", "GOOGLE_"))}
    env.update({"PROBE_SECRET": SECRET, "PYTHONUNBUFFERED": "1", **(extra_env or {})})
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", target, "--host", "127.0.0.1", "--port", str(port)],
        cwd=BACKEND,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    responses = []
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                httpx.get(f"{base}/health", timeout=0.5)
                break
            except httpx.TransportError:
                time.sleep(0.1)
        else:
            pytest.fail("uvicorn did not start")
        for path in requests:
            try:
                res = httpx.get(f"{base}{path}", timeout=5)
                responses.append((res.status_code, dict(res.headers), res.text))
            except httpx.HTTPError as e:  # ストリーミング途中で切断された場合など
                responses.append((None, {}, type(e).__name__))
        time.sleep(0.3)
    finally:
        proc.terminate()
        output, _ = proc.communicate(timeout=10)
    return responses, output


def test_unhandled_exceptions_are_not_relogged_by_uvicorn():
    responses, log = run_uvicorn(
        "tests.uvicorn_probe_app:app", ["/probe/boom", "/probe/stream"]
    )
    (boom_status, boom_headers, boom_body), (stream_status, _, stream_body) = responses

    assert boom_status == 500
    assert '"code":"internal_error"' in boom_body
    # ストリーミング開始後の失敗: 200 のまま途中で終わる（500 を二重送信しない）
    assert stream_status in (200, None)
    assert "internal_error" not in stream_body

    assert "Unhandled exception" in log
    assert "error_type=RuntimeError" in log
    assert "response_started=True" in log
    assert "error_type=ExceptionGroup" not in log  # 1 要素のグループは中身の型で記録する
    assert "Exception in ASGI application" not in log  # uvicorn に例外が届いていない
    assert SECRET not in log
    assert SECRET not in boom_body + str(boom_headers) + stream_body


def test_log_filter_sanitizes_exceptions_that_reach_uvicorn():
    _, log = run_uvicorn("tests.uvicorn_probe_app:escaping_app", ["/"])
    assert "Exception in ASGI application" in log
    assert "error_type=RuntimeError" in log
    assert SECRET not in log


def test_control_without_filter_would_leak():
    """対照実験: フィルターを外すと uvicorn の再ログに秘密値が出る（= 上のテストが有効）。"""
    _, log = run_uvicorn(
        "tests.uvicorn_probe_app:escaping_app", ["/"], {"PROBE_REMOVE_FILTER": "1"}
    )
    assert SECRET in log
