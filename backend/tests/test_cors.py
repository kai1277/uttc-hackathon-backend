"""配信される ASGI アプリ全体に CORS が適用されること（BE01-04）。

app.main:app（Cloud Run / Docker が起動するもの）と、それと同じ create_app() で作った
アプリにテスト用ルートを足したものを使う。
"""

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.errors import ConflictError
from app.main import app as served_app
from app.main import create_app
from app.middleware import UnhandledExceptionMiddleware

ALLOWED = "https://uttc-preview.vercel.app"  # allow_origin_regex で許可される
DENIED = "https://evil.example.com"


class Payload(BaseModel):
    price: int


@pytest.fixture(scope="module")
def client() -> TestClient:
    app = create_app()

    @app.post("/test/validate")
    def validate(payload: Payload) -> dict:
        return {}

    @app.get("/test/conflict")
    def conflict() -> dict:
        raise ConflictError("すでに購入されています")

    @app.get("/test/boom")
    def boom() -> dict:
        raise RuntimeError("boom")

    return TestClient(app)


def test_served_app_keeps_startup_contract():
    assert isinstance(served_app, FastAPI)  # dependency_overrides も従来どおり使える
    # 外側 → 内側: CORS → UnhandledExceptionMiddleware
    assert [m.cls for m in served_app.user_middleware] == [
        CORSMiddleware,
        UnhandledExceptionMiddleware,
    ]


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [("GET", "/health", 200), ("GET", "/api/nope", 404), ("DELETE", "/health", 405)],
)
def test_served_app_responses_have_cors(method, path, status):
    res = TestClient(served_app).request(method, path, headers={"Origin": ALLOWED})
    assert res.status_code == status
    assert res.headers["access-control-allow-origin"] == ALLOWED


@pytest.mark.parametrize(
    ("method", "path", "kwargs", "status"),
    [
        ("POST", "/test/validate", {"json": {"price": "x"}}, 422),
        ("GET", "/test/conflict", {}, 409),
        ("GET", "/test/boom", {}, 500),
    ],
)
def test_error_responses_have_cors(client, method, path, kwargs, status):
    res = client.request(method, path, headers={"Origin": ALLOWED}, **kwargs)
    assert res.status_code == status
    assert res.headers["access-control-allow-origin"] == ALLOWED
    assert "error" in res.json()


def test_preflight():
    res = TestClient(served_app).options(
        "/health",
        headers={
            "Origin": ALLOWED,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,authorization",
        },
    )
    assert res.status_code == 200
    assert res.headers["access-control-allow-origin"] == ALLOWED
    assert "POST" in res.headers["access-control-allow-methods"]
    assert "access-control-allow-credentials" not in res.headers  # 既存設定のまま


def test_denied_origin_500_has_no_allow_origin(client):
    res = client.get("/test/boom", headers={"Origin": DENIED})
    assert res.status_code == 500
    assert "access-control-allow-origin" not in res.headers
