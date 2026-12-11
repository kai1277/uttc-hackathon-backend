import pytest

from app.config import get_settings
from app.db import get_engine, get_health_engine, get_session_factory
from app.integrations import gemini


def _clear_caches() -> None:
    get_settings.cache_clear()
    get_engine.cache_clear()
    get_health_engine.cache_clear()
    get_session_factory.cache_clear()
    gemini.clear_client_cache()


@pytest.fixture(autouse=True)
def clear_caches():
    """テスト間で設定・Engine・Gemini クライアントのキャッシュを持ち越さない。"""
    _clear_caches()
    yield
    _clear_caches()
