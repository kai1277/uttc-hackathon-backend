"""SQLAlchemy ORM モデル。

新しいモデルを追加したら、ここで import して Base.metadata に登録すること
（Alembic の autogenerate は app.models を import してテーブル定義を検出する）。
業務テーブルの追加は DB スキーマ変更にあたるため、事前に承認を得ること。
"""

from app.db import Base
from app.models.ai_usage_event import AiUsageEvent
from app.models.category import Category
from app.models.enums import ItemCondition, ItemStatus, TransactionStatus
from app.models.image_upload import ImageUpload
from app.models.item import Item
from app.models.item_image import ItemImage
from app.models.transaction import Transaction
from app.models.user import User

__all__ = [
    "AiUsageEvent",
    "Base",
    "Category",
    "ImageUpload",
    "Item",
    "ItemCondition",
    "ItemImage",
    "ItemStatus",
    "Transaction",
    "TransactionStatus",
    "User",
]
