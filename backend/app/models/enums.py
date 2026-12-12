"""業務 Enum の単一の定義元（docs/database-schema.md §3）。

- DB はネイティブ ENUM を使わず `VARCHAR(20)` + CHECK 制約で値を制限する（D2）。
- モデル・Pydantic スキーマの両方からこの StrEnum を参照する。
- 値を変更する場合は CHECK 制約のマイグレーションを手書きで追加する（事前承認が必要）。
"""

from enum import StrEnum


class ItemCondition(StrEnum):
    NEW = "new"
    LIKE_NEW = "like_new"
    GOOD = "good"
    FAIR = "fair"
    POOR = "poor"
    VERY_POOR = "very_poor"


class ItemStatus(StrEnum):
    LISTED = "listed"
    RESERVED = "reserved"
    SOLD = "sold"
    WITHDRAWN = "withdrawn"


class TransactionStatus(StrEnum):
    PURCHASED = "purchased"
    SHIPPED = "shipped"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


def sql_in(column: str, values: type[StrEnum] | tuple[str, ...]) -> str:
    """CHECK 制約用の `column IN ('a','b')`。値は定義済みの定数のみ（入力値を渡さない）。"""
    items = [m.value for m in values] if isinstance(values, type) else list(values)
    return f"{column} IN ({','.join(repr(v) for v in items)})"
