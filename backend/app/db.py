from functools import lru_cache

from sqlalchemy import Engine, create_engine

from app.config import get_settings


@lru_cache
def get_engine() -> Engine | None:
    url = get_settings().sqlalchemy_url
    if not url:
        return None
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=2)
