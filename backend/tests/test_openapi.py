"""OpenAPI の 422 定義と実際のレスポンスが一致すること（BE01-05）。"""

from fastapi import APIRouter
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.main import app as served_app
from app.main import create_app
from app.schemas.errors import CommonValidationErrorResponse, error_responses

REF = "#/components/schemas/"


class ItemIn(BaseModel):
    title: str
    price: int


def make_app():
    app = create_app()
    router = APIRouter(prefix="/api/test-items")

    @router.post("", status_code=201, responses=error_responses(409))
    def create(item: ItemIn) -> dict:
        return {}

    @router.get("/{item_id}", responses=error_responses(404))
    def get(item_id: int) -> dict:
        return {}

    app.include_router(router)
    return app


def test_422_refers_to_common_model():
    schema = make_app().openapi()
    for path, method in [("/api/test-items", "post"), ("/api/test-items/{item_id}", "get")]:
        response = schema["paths"][path][method]["responses"]["422"]
        assert response["content"]["application/json"]["schema"] == {
            "$ref": f"{REF}CommonValidationErrorResponse"
        }
    components = schema["components"]["schemas"]
    assert "HTTPValidationError" not in components
    assert "ValidationError" not in components
    for name in (
        "CommonValidationErrorResponse",
        "CommonValidationErrorBody",
        "CommonValidationErrorItem",
        "CommonErrorResponse",
        "CommonErrorBody",
    ):
        assert name in components


def test_common_error_model_schema_shape():
    components = make_app().openapi()["components"]["schemas"]
    body = components["CommonErrorBody"]
    assert set(body["required"]) == {"code", "message", "details"}
    assert {"type": "null"} in body["properties"]["details"]["anyOf"]

    vbody = components["CommonValidationErrorBody"]
    assert set(vbody["required"]) == {"code", "message", "details"}
    assert vbody["properties"]["details"]["items"] == {"$ref": f"{REF}CommonValidationErrorItem"}
    item = components["CommonValidationErrorItem"]
    assert set(item["required"]) == {"loc", "type", "msg"}


def test_error_responses_helper():
    schema = make_app().openapi()
    resp = schema["paths"]["/api/test-items"]["post"]["responses"]["409"]
    assert resp["content"]["application/json"]["schema"] == {"$ref": f"{REF}CommonErrorResponse"}


def test_actual_422_matches_model():
    res = TestClient(make_app()).post("/api/test-items", json={"title": 1})
    assert res.status_code == 422
    body = CommonValidationErrorResponse.model_validate(res.json())
    assert body.error.code == "validation_error"
    assert all(isinstance(p, str | int) for d in body.error.details for p in d.loc)


def test_served_openapi_and_docs():
    client = TestClient(served_app)
    schema = client.get("/openapi.json").json()
    # ヘルスチェックの定義は変更しない（パラメーターがないので 422 も載らない）
    for path in ("/health", "/health/db", "/health/gemini"):
        assert list(schema["paths"][path]["get"]["responses"]) == ["200"]
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "swagger-ui" in docs.text


def test_same_named_user_models_are_not_overwritten():
    """共通エラーモデルは固有のコンポーネント名を使い、同名の業務モデルを上書きしない。"""

    class ErrorResponse(BaseModel):  # 業務側の同名モデル（共通モデルとは別物）
        reason: str

    class ValidationErrorItem(BaseModel):
        sku: str

    class ErrorBody(BaseModel):
        note: str

    app = create_app()

    @app.post("/api/test-synthetic")
    def synthetic(item: ValidationErrorItem) -> ErrorResponse:
        return ErrorResponse(reason="x")

    @app.get("/api/test-synthetic-body")
    def synthetic_body() -> ErrorBody:
        return ErrorBody(note="x")

    components = app.openapi()["components"]["schemas"]
    assert set(components["ErrorResponse"]["properties"]) == {"reason"}
    assert set(components["ValidationErrorItem"]["properties"]) == {"sku"}
    assert set(components["ErrorBody"]["properties"]) == {"note"}
    assert set(components["CommonErrorResponse"]["properties"]) == {"error"}
    assert set(components["CommonValidationErrorItem"]["properties"]) == {"loc", "type", "msg"}
    op = app.openapi()["paths"]["/api/test-synthetic"]["post"]["responses"]
    assert op["422"]["content"]["application/json"]["schema"] == {
        "$ref": f"{REF}CommonValidationErrorResponse"
    }
    assert op["200"]["content"]["application/json"]["schema"] == {"$ref": f"{REF}ErrorResponse"}


def test_conflicting_common_name_fails_loudly():
    import pytest

    class CommonErrorResponse(BaseModel):  # 万一、固有名と衝突した場合は上書きせずに失敗させる
        other: int

    app = create_app()

    @app.get("/api/test-conflict")
    def conflict() -> CommonErrorResponse:
        return CommonErrorResponse(other=1)

    with pytest.raises(RuntimeError, match="CommonErrorResponse"):
        app.openapi()
