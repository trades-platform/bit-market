"""Pytest configuration.

Isolate the test database from the development database. The application's
async engine is created at import time from ``DATABASE_URL``, and the screening
seed fixtures wipe the instrument/group tables, so tests MUST NOT run against
``data/bit-market.db``. Point them at a dedicated, disposable test database
before any application module is imported.
"""

import os
from pathlib import Path

_TEST_DB_PATH = Path("data/test.db")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///./{_TEST_DB_PATH.as_posix()}"

# Start each test session from a clean database file.
_TEST_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
if _TEST_DB_PATH.exists():
    _TEST_DB_PATH.unlink()
