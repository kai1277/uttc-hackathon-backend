import pytest

from app.config import get_settings
from app.db import get_engine, get_health_engine, get_session_factory
from app.integrations import firebase, gemini


def _clear_caches() -> None:
    get_settings.cache_clear()
    get_engine.cache_clear()
    get_health_engine.cache_clear()
    get_session_factory.cache_clear()
    gemini.clear_client_cache()
    firebase.reset_app()


@pytest.fixture(autouse=True)
def clear_caches():
    """テスト間で設定・Engine・Gemini クライアント・Firebase アプリのキャッシュを持ち越さない。"""
    _clear_caches()
    yield
    _clear_caches()
