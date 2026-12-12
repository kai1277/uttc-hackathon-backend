"""カテゴリの DB アクセス。commit しない（トランザクション境界は services）。"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Category


def list_all(db: Session) -> list[Category]:
    """sort_order 昇順、同値は name 昇順（id は安定化のため）。"""
    query = select(Category).order_by(Category.sort_order, Category.name, Category.id)
    return list(db.scalars(query))


def get(db: Session, category_id: UUID) -> Category | None:
    return db.get(Category, category_id)
