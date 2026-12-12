"""モデル共通の列定義（docs/database-schema.md §1）。"""

import uuid
from datetime import datetime
from typing import Annotated

from sqlalchemy import DateTime, Uuid, func
from sqlalchemy.orm import mapped_column

# 価格の範囲（商品価格・取引価格・購入時の照合価格で共通。D4）
PRICE_MIN = 1
PRICE_MAX = 9_999_999
PRICE_RANGE_SQL = f"price BETWEEN {PRICE_MIN} AND {PRICE_MAX}"

UuidPk = Annotated[uuid.UUID, mapped_column(Uuid, primary_key=True, default=uuid.uuid4)]
CreatedAt = Annotated[
    datetime, mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
]
UpdatedAt = Annotated[
    datetime,
    mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),  # Core の UPDATE 文では働かないので updated_at=func.now() を明示する
    ),
]
