"""app/schemas/common.py の検証。"""

import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from pydantic import BaseModel, TypeAdapter, ValidationError

from app.config import Settings
from app.main import create_app
from app.models import User
from app.schemas.common import (
    Pagination,
    PaginationParams,
    Price,
    QueryPrice,
    UserPublic,
    UtcDatetime,
)

JST = timezone(timedelta(hours=9))


class _Stamp(BaseModel):
    at: UtcDatetime


def test_utc_datetime_converts_aware_values_to_z():
    stamp = _Stamp(at=datetime(2026, 12, 12, 12, 20, tzinfo=JST))
    assert stamp.at == datetime(2026, 12, 12, 3, 20, tzinfo=UTC)
    assert stamp.model_dump(mode="json") == {"at": "2026-12-12T03:20:00Z"}


def test_utc_datetime_treats_naive_values_as_utc():
    stamp = _Stamp(at=datetime(2026, 12, 12, 3, 20))
    assert stamp.model_dump_json() == '{"at":"2026-12-12T03:20:00Z"}'


@pytest.mark.parametrize("value", [1, 9_999_999])
def test_price_accepts_range(value):
    assert TypeAdapter(Price).validate_python(value) == value


@pytest.mark.parametrize("value", [0, 10_000_000, -1])
def test_price_rejects_out_of_range(value):
    with pytest.raises(ValidationError):
        TypeAdapter(Price).validate_python(value)


# JSON ボディでの Price（strict）
@pytest.mark.parametrize("raw", ["1", "9999999"])
def test_price_json_accepts_bounds(raw):
    assert TypeAdapter(Price).validate_json(raw) == int(raw)


@pytest.mark.parametrize(
    ("raw", "err_type"),
    [
        ("true", "int_type"),
        ("false", "int_type"),
        ('"1000"', "int_type"),
        ("1.0", "int_type"),
        ("1000.0", "int_type"),
        ("1.25", "int_type"),
        ("0", "greater_than_equal"),
        ("10000000", "less_than_equal"),
    ],
)
def test_price_json_rejects_non_strict_int(raw, err_type):
    with pytest.raises(ValidationError) as exc:
        TypeAdapter(Price).validate_json(raw)
    assert [e["type"] for e in exc.value.errors()] == [err_type]


@pytest.mark.parametrize("value", [True, False, "1000", 1.0, 1.25])
def test_price_python_rejects_non_int(value):
    with pytest.raises(ValidationError):
        TypeAdapter(Price).validate_python(value)


def test_price_json_schema_keeps_integer_range():
    assert TypeAdapter(Price).json_schema() == {
        "type": "integer",
        "minimum": 1,
        "maximum": 9_999_999,
        "description": "日本円の整数",
    }


def test_user_public_display_name_length():
    base = {"id": uuid.uuid4(), "created_at": datetime(2026, 12, 12, tzinfo=UTC)}
    assert UserPublic(**base, display_name="あ" * 50).display_name == "あ" * 50
    for bad in ["", "あ" * 51]:
        with pytest.raises(ValidationError):
            UserPublic(**base, display_name=bad)
    prop = UserPublic.model_json_schema()["properties"]["display_name"]
    assert (prop["minLength"], prop["maxLength"]) == (1, 50)


@pytest.mark.parametrize(
    ("firebase", "gcp", "expected"),
    [("fb-proj", "gcp-proj", "fb-proj"), (None, "gcp-proj", "gcp-proj"), (None, None, None)],
)
def test_firebase_project_id_fallback(firebase, gcp, expected):
    settings = Settings(_env_file=None, firebase_project_id=firebase, google_cloud_project=gcp)
    assert settings.firebase_project_id_or_default == expected


def test_user_public_from_orm_excludes_firebase_uid():
    user = User(
        id=uuid.uuid4(),
        firebase_uid="secret-uid",
        display_name="たろう",
        created_at=datetime(2026, 12, 12, 12, 15, tzinfo=JST),
    )
    body = UserPublic.model_validate(user).model_dump(mode="json")
    assert body == {
        "id": str(user.id),
        "display_name": "たろう",
        "created_at": "2026-12-12T03:15:00Z",
    }
    assert set(UserPublic.model_json_schema()["properties"]) == {"id", "display_name", "created_at"}


@pytest.fixture
def client():
    app = create_app()
    router = APIRouter()

    @router.get("/_test/page")
    def page(p: Pagination) -> PaginationParams:
        return p

    class _PriceBody(BaseModel):
        price: Price
        expected_price: Price

    @router.post("/_test/price")
    def price(body: _PriceBody) -> _PriceBody:
        return body

    @router.get("/_test/search")
    def search(
        min_price: QueryPrice | None = None, max_price: QueryPrice | None = None
    ) -> dict[str, int | None]:
        return {"min_price": min_price, "max_price": max_price}

    app.include_router(router)
    return TestClient(app)


def test_pagination_defaults(client):
    assert client.get("/_test/page").json() == {"limit": 20, "offset": 0}
    assert client.get("/_test/page?limit=100&offset=10000").json() == {
        "limit": 100,
        "offset": 10000,
    }


@pytest.mark.parametrize(
    ("query", "field"),
    [
        ("limit=0", "limit"),
        ("limit=101", "limit"),
        ("offset=-1", "offset"),
        ("offset=10001", "offset"),
        ("limit=abc", "limit"),
    ],
)
def test_pagination_out_of_range_is_common_422(client, query, field):
    res = client.get(f"/_test/page?{query}")
    assert res.status_code == 422
    error = res.json()["error"]
    assert error["code"] == "validation_error"
    assert [d["loc"] for d in error["details"]] == [["query", field]]
    assert "abc" not in res.text  # 入力値を返さない


def test_price_body_accepts_ints(client):
    body = {"price": 1, "expected_price": 9_999_999}
    res = client.post("/_test/price", json=body)
    assert res.status_code == 200
    assert res.json() == body


@pytest.mark.parametrize(
    ("value", "err_type"),
    [
        (True, "int_type"),
        (False, "int_type"),
        ("1000", "int_type"),
        (1.0, "int_type"),
        (1.25, "int_type"),
        (0, "greater_than_equal"),
        (10_000_000, "less_than_equal"),
    ],
)
@pytest.mark.parametrize("field", ["price", "expected_price"])
def test_price_body_rejects_with_common_422(client, field, value, err_type):
    body = {"price": 1000, "expected_price": 1000, field: value}
    res = client.post("/_test/price", json=body)
    assert res.status_code == 422
    error = res.json()["error"]
    assert error["code"] == "validation_error"
    assert [(d["loc"], d["type"]) for d in error["details"]] == [(["body", field], err_type)]


def test_query_price_accepts_int_strings(client):
    assert client.get("/_test/search").json() == {"min_price": None, "max_price": None}
    res = client.get("/_test/search?min_price=1&max_price=9999999")
    assert res.status_code == 200
    assert res.json() == {"min_price": 1, "max_price": 9_999_999}


@pytest.mark.parametrize(
    ("raw", "err_type"),
    [
        ("1.0", "int_parsing"),
        ("1.25", "int_parsing"),
        ("true", "int_parsing"),
        ("false", "int_parsing"),
        ("abc", "int_parsing"),
        ("1_000", "int_parsing"),
        ("+5", "int_parsing"),
        ("-1", "int_parsing"),
        ("", "int_parsing"),
        ("1" * 100, "int_parsing"),
        ("0", "greater_than_equal"),
        ("10000000", "less_than_equal"),
    ],
)
def test_query_price_rejects_invalid_with_common_422(client, raw, err_type):
    res = client.get("/_test/search", params={"min_price": raw})
    assert res.status_code == 422
    error = res.json()["error"]
    assert error["code"] == "validation_error"
    assert [(d["loc"], d["type"]) for d in error["details"]] == [(["query", "min_price"], err_type)]


def test_query_price_openapi_is_integer_range(client):
    params = client.get("/openapi.json").json()["paths"]["/_test/search"]["get"]["parameters"]
    schema = next(p for p in params if p["name"] == "min_price")["schema"]
    integer = next(s for s in schema["anyOf"] if s.get("type") == "integer")
    assert (integer["minimum"], integer["maximum"]) == (1, 9_999_999)


def test_query_price_python_rejects_bool():
    with pytest.raises(ValidationError):
        TypeAdapter(QueryPrice).validate_python(True)
