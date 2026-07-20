"""Pytest configuration.

Isolate the test database from the development database. The application's
async engine is created at import time from ``DATABASE_URL``, and the screening
seed fixtures wipe the instrument/group tables, so tests MUST NOT run against
``data/bit-market.db``. Point them at a dedicated, disposable test database
before any application module is imported.
"""

import os
from pathlib import Path

import pytest

_TEST_DB_PATH = Path("data/test.db")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///./{_TEST_DB_PATH.as_posix()}"

# Keep the K-line disk cache out of the test working tree: default-constructed
# services (e.g. a bare ScreeningService) build the cache from settings, which
# would otherwise create data/kline-cache-*.db. Tests that need the cache inject
# their own instance against a tmp path.
os.environ.setdefault("KLINE_CACHE_ENABLED", "false")

# Start each test session from a clean database file.
_TEST_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
if _TEST_DB_PATH.exists():
    _TEST_DB_PATH.unlink()


@pytest.fixture(scope="session", autouse=True)
def _configure_market_data():
    """Configure core-data domain routing for the test session.

    The market/K-line endpoints call core-data's ``get_kline``, which needs a
    backend route per domain. The app sets these up in its ``lifespan``, but the
    tests use a bare ``TestClient(app)`` that never runs ``lifespan``, so the
    routes must be configured here.
    """
    from app.core.config import get_settings
    from app.main import configure_market_data

    configure_market_data(get_settings())
    yield
