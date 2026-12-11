"""422 レスポンスから入力値・入力由来のキー・Pydantic の msg / ctx が漏れないこと（BE01-01）。"""

from typing import Annotated

import pytest
from fastapi import Body, Header, Query
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_core import PydanticCustomError

from app.errors import sanitize_validation_errors
from app.main import create_app
from app.schemas.errors import CommonValidationErrorResponse

# FastAPI 0.115 と pydantic 2.14 の組み合わせで、alias 付きフィールドを持つボディモデルに
# 出る警告（動作には影響しない）。本テストの対象外なのでこのモジュールでのみ抑止する。
pytestmark = pytest.mark.filterwarnings(
    "ignore::pydantic.warnings.UnsupportedFieldAttributeWarning"
)

SECRET = "SYNTH-SECRET-422-c0ffee"


class Address(BaseModel):
    zip_code: str = Field(pattern=r"^\d{7}$")


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1)
    price: int = Field(gt=0)
    address: Address | None = None
    tags: list[str] = []
    attributes: dict[str, int] = {}
    secret_code: str | None = None
    custom: str | None = None
    nickname: str | None = Field(default=None, alias="displayName", max_length=20)
    addresses: dict[str, Address] = {}

    @field_validator("secret_code")
    @classmethod
    def reject_with_value_in_message(cls, v: str) -> str:
        raise ValueError(f"rejected value: {v}")

    @field_validator("custom")
    @classmethod
    def unknown_error_type(cls, v: str) -> str:
        raise PydanticCustomError("my_custom_error", "custom says {value}", {"value": v})


@pytest.fixture(scope="module")
def client() -> TestClient:
    app = create_app()

    @app.post("/test/items")
    def create_item(item: Item) -> dict:
        return {}

    @app.post("/test/multi")
    def multi(item: Item, note: Annotated[dict[str, int], Body()]) -> dict:
        return {}

    @app.get("/test/search")
    def search(
        limit: Annotated[int, Query(le=100)] = 20,
        x_token: Annotated[str | None, Header(min_length=10)] = None,
    ) -> dict:
        return {}

    return TestClient(app)


def err(loc: list, type_: str, msg: str) -> dict:
    return {"loc": loc, "type": type_, "msg": msg}


def post_invalid(client: TestClient, payload: dict) -> list[dict]:
    res = client.post("/test/items", json=payload)
    assert res.status_code == 422
    assert SECRET not in res.text
    body = CommonValidationErrorResponse.model_validate(res.json())  # 共通モデルと一致すること
    for item in body.error.details:
        assert set(item.model_dump()) == {"loc", "type", "msg"}
    return [item.model_dump() for item in body.error.details]


def test_normal_validation_error(client):
    details = post_invalid(client, {"title": "", "price": "abc"})
    assert err(["body", "title"], "string_too_short", "文字数が足りません") in details
    assert err(["body", "price"], "int_parsing", "整数で入力してください") in details


def test_missing_field(client):
    details = post_invalid(client, {"title": "ok"})
    assert details == [{"loc": ["body", "price"], "type": "missing", "msg": "必須項目です"}]


def test_custom_validator_message_with_input_is_not_exposed(client):
    details = post_invalid(client, {"title": "ok", "price": 1, "secret_code": SECRET})
    assert details == [
        {"loc": ["body", "secret_code"], "type": "value_error", "msg": "入力値が正しくありません"}
    ]


def test_input_derived_dict_key_is_not_exposed(client):
    details = post_invalid(client, {"title": "ok", "price": 1, "attributes": {SECRET: "x"}})
    # loc は入力由来のキーの手前で打ち切る
    assert details == [
        {"loc": ["body", "attributes"], "type": "int_parsing", "msg": "整数で入力してください"}
    ]


def test_extra_forbidden_key_is_not_exposed(client):
    details = post_invalid(client, {"title": "ok", "price": 1, SECRET: "x"})
    assert details == [err(["body"], "extra_forbidden", "許可されていない項目です")]


def test_nested_model_and_list_index(client):
    details = post_invalid(
        client,
        {"title": "ok", "price": 1, "address": {"zip_code": SECRET}, "tags": ["a", 123]},
    )
    assert {
        "loc": ["body", "address", "zip_code"],
        "type": "string_pattern_mismatch",
        "msg": "形式が正しくありません",
    } in details
    assert err(["body", "tags", 1], "string_type", "文字列で入力してください") in details


def test_unknown_error_type_falls_back(client):
    details = post_invalid(client, {"title": "ok", "price": 1, "custom": SECRET})
    assert details == [
        {"loc": ["body", "custom"], "type": "invalid_value", "msg": "入力値が正しくありません"}
    ]


def test_invalid_json_body(client):
    res = client.post(
        "/test/items",
        content=f'{{"title": "{SECRET}", ',
        headers={"content-type": "application/json"},
    )
    assert res.status_code == 422
    assert SECRET not in res.text
    assert res.json()["error"]["details"][0]["type"] == "json_invalid"


def test_query_and_header_params(client):
    res = client.get("/test/search", params={"limit": 1000}, headers={"x-token": "short"})
    assert res.status_code == 422
    details = res.json()["error"]["details"]
    assert err(["query", "limit"], "less_than_equal", "値が大きすぎます") in details
    assert err(["header", "x-token"], "string_too_short", "文字数が足りません") in details


def test_sanitizer_handles_unexpected_shapes():
    errors = [
        {"type": "value_error", "loc": ("body", SECRET), "msg": SECRET, "input": SECRET,
         "ctx": {"error": SECRET}},
        {"type": SECRET, "loc": (SECRET,)},
        {"type": "missing", "loc": ("body", True, "x")},
        {"type": "missing", "loc": ("body", 10_000_000)},
        "not-a-dict",
    ]
    items = [i.model_dump() for i in sanitize_validation_errors(errors)]
    assert SECRET not in str(items)
    assert items[0] == {"loc": ["body"], "type": "value_error", "msg": "入力値が正しくありません"}
    assert items[1] == {"loc": [], "type": "invalid_value", "msg": "入力値が正しくありません"}
    assert items[2]["loc"] == ["body"]
    assert items[3]["loc"] == ["body"]
    assert items[4]["type"] == "invalid_value"


def test_dict_key_matching_known_field_or_alias_is_not_exposed(client):
    """BE01-R1-03: 動的な辞書キーが既知のフィールド名・alias と一致しても、
    辞書に入る前で打ち切る。"""
    details = post_invalid(
        client,
        {
            "title": "ok",
            "price": 1,
            "attributes": {"price": "x", "displayName": "y", "zip_code": "z", "title": "w"},
            "addresses": {"zip_code": {"zip_code": "bad"}, "price": {"zip_code": 1}},
        },
    )
    assert details
    for item in details:
        assert item["loc"] in (["body", "attributes"], ["body", "addresses"])


def test_alias_field_is_reported_by_alias(client):
    details = post_invalid(client, {"title": "ok", "price": 1, "displayName": "x" * 21})
    assert details == [err(["body", "displayName"], "string_too_long", "文字数が多すぎます")]


def test_multiple_body_params(client):
    res = client.post(
        "/test/multi",
        json={"item": {"title": "ok", "price": "x"}, "note": {"title": "not-int"}},
    )
    assert res.status_code == 422
    details = res.json()["error"]["details"]
    assert err(["body", "item", "price"], "int_parsing", "整数で入力してください") in details
    assert err(["body", "note"], "int_parsing", "整数で入力してください") in details
