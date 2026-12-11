from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.errors import NotFoundError
from app.main import create_app


class Payload(BaseModel):
    name: str
    price: int


def make_client() -> TestClient:
    app = create_app()

    @app.get("/test/not-found")
    def not_found() -> dict:
        raise NotFoundError("商品が見つかりません")

    @app.post("/test/validate")
    def validate(payload: Payload) -> dict:
        return payload.model_dump()

    @app.get("/test/boom")
    def boom() -> dict:
        raise RuntimeError("secret-internal-detail")

    # 500 のときもレスポンスを検証できるよう、例外を再送出させない
    return TestClient(app, raise_server_exceptions=False)


def test_app_error_uses_common_format():
    res = make_client().get("/test/not-found")
    assert res.status_code == 404
    assert res.json() == {
        "error": {"code": "not_found", "message": "商品が見つかりません", "details": None}
    }


def test_validation_error_uses_common_format_without_input():
    res = make_client().post("/test/validate", json={"name": "secret-password", "price": "x"})
    assert res.status_code == 422
    body = res.json()["error"]
    assert body["code"] == "validation_error"
    assert body["details"][0]["loc"] == ["body", "price"]
    assert "secret-password" not in res.text


def test_unhandled_error_is_not_leaked(caplog):
    with caplog.at_level("ERROR", logger="uvicorn.error"):
        res = make_client().get("/test/boom")
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "internal_error"
    assert "secret-internal-detail" not in res.text
    assert "RuntimeError" in caplog.text


def test_unknown_path_uses_common_format():
    res = make_client().get("/api/does-not-exist")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "not_found"


def test_method_not_allowed():
    res = make_client().delete("/health")
    assert res.status_code == 405
    assert res.json()["error"]["code"] == "method_not_allowed"
