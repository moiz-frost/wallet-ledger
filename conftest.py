import pytest


@pytest.fixture(autouse=True)
def _isolate_cache(settings):
    """Per-test in-memory cache so rate-limit state never leaks across tests or runs."""
    settings.CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    from django.core.cache import cache

    cache.clear()
    yield
