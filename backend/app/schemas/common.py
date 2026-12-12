"""後続タスクが共有するスキーマ・型（docs/architecture.md §4.2）。

- `UtcDatetime`: レスポンスの日時を UTC（`2026-12-12T03:20:00Z`）に正規化する
- `Price`: 価格（1〜9,999,999 円の整数。商品価格・取引価格・照合価格で共通。D4）。
  JSON ボディ用の strict 型（真偽値・数値文字列・小数を拒否）
- `QueryPrice`: クエリパラメーター用の価格（`min_price` / `max_price`）。整数文字列のみ受理
- `UserPublic`: 公開ユーザー情報（`firebase_uid` を含めない）
- `PaginationParams` / `Pagination`: limit / offset のクエリパラメーター

ページのレスポンスは具体的なクラス（`ItemSummaryPage` 等）で各タスクが定義する
（Pydantic のクラス名 = docs/openapi.yaml のコンポーネント名）。
このファイルの変更は事前に調整すること。
"""

import re
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field
from pydantic_core import PydanticCustomError

from app.models._types import PRICE_MAX, PRICE_MIN

PAGE_LIMIT_DEFAULT = 20
PAGE_LIMIT_MAX = 100
PAGE_OFFSET_MAX = 10_000


def to_utc(value: datetime) -> datetime:
    """UTC の aware datetime に変換する。

    TIMESTAMPTZ は UTC で保存しているので、タイムゾーンを持たない値（SQLite 等）は UTC とみなす。
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


# 出力は ISO 8601 の "…Z"（Pydantic は UTC を "Z" で出力する）
UtcDatetime = Annotated[datetime, AfterValidator(to_utc)]

# JSON ボディ用。strict なので true / false・"1000"・1.0・1.25 は 422（int_type）
Price = Annotated[int, Field(strict=True, ge=PRICE_MIN, le=PRICE_MAX, description="日本円の整数")]

# クエリ文字列は常に文字列で届くので strict にできない。Pydantic の lax な int 変換は
# "1.0"・"1_000"・" 5"・"+5" も受理してしまうため、ASCII の数字だけの文字列に限定する
# （桁数の上限は巨大な文字列の変換を避けるため。範囲は ge / le で検証する）
_QUERY_INT_RE = re.compile(r"[0-9]{1,16}")


def _parse_query_price(value: object) -> object:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and _QUERY_INT_RE.fullmatch(value):
        return int(value)
    raise PydanticCustomError("int_parsing", "Input should be a valid integer")


# 商品検索の min_price / max_price 用（`min_price: QueryPrice | None = None`）
QueryPrice = Annotated[
    int,
    # Field を先に置く（後ろに置くと JSON Schema が minimum / maximum にならない）
    Field(ge=PRICE_MIN, le=PRICE_MAX, description="日本円の整数"),
    BeforeValidator(_parse_query_price),
]


class UserPublic(BaseModel):
    """公開ユーザー情報（firebase_uid 等の認証情報は含めない）。"""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    display_name: str = Field(min_length=1, max_length=50)
    created_at: UtcDatetime


class PaginationParams(BaseModel):
    limit: int = Field(PAGE_LIMIT_DEFAULT, ge=1, le=PAGE_LIMIT_MAX)
    offset: int = Field(0, ge=0, le=PAGE_OFFSET_MAX)


def get_pagination(
    limit: Annotated[int, Query(ge=1, le=PAGE_LIMIT_MAX)] = PAGE_LIMIT_DEFAULT,
    offset: Annotated[int, Query(ge=0, le=PAGE_OFFSET_MAX)] = 0,
) -> PaginationParams:
    """クエリの limit / offset を検証する（範囲外は 422）。"""
    return PaginationParams(limit=limit, offset=offset)


# エンドポイントの引数に `page: Pagination` と書いて受け取る
Pagination = Annotated[PaginationParams, Depends(get_pagination)]
