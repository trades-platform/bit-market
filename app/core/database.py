from collections.abc import AsyncGenerator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings

_settings = get_settings()
_is_sqlite = _settings.database_url.startswith("sqlite")
# A second writer process (the scheduler) shares the SQLite file with the web
# workers; a busy timeout lets writers wait for the lock instead of erroring.
_connect_args = {"timeout": 30} if _is_sqlite else {}
engine = create_async_engine(_settings.database_url, echo=False, connect_args=_connect_args)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


if _is_sqlite:

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _record):  # pragma: no cover - driver glue
        # WAL improves read/write concurrency across the web + scheduler processes.
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=30000")
        finally:
            cursor.close()


class Base(DeclarativeBase):
    pass


async def init_db() -> None:
    # In multi-worker setups several processes hit create_all concurrently.
    # SQLAlchemy uses "CREATE TABLE IF NOT EXISTS" internally, but SQLite can
    # still raise OperationalError when two workers race on DDL.  Retry once.
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    except Exception:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session() as session:
        yield session
