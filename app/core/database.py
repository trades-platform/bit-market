from collections.abc import AsyncGenerator
from uuid import uuid4

import structlog
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings

logger = structlog.get_logger(__name__)

# Exact RFC 4122 UUID4 SQL expression (design D13): version nibble = '4',
# variant nibble in {'8','9','a','b'} via (random() & 3) without abs(random()).
_SQLITE_UUID4_EXPR = (
    "lower(hex(randomblob(4))) || '-' || "
    "lower(hex(randomblob(2))) || '-4' || "
    "substr(lower(hex(randomblob(2))), 2) || '-' || "
    "substr('89ab', 1 + (random() & 3), 1) || "
    "substr(lower(hex(randomblob(2))), 2) || '-' || "
    "lower(hex(randomblob(6)))"
)

_PRIMARY_IDENTITY_COLUMNS: tuple[tuple[str, str, str, str], ...] = (
    ("users", "subject_id", "ix_users_subject_id", "trg_users_subject_id_fill"),
    ("groups", "uuid", "ix_groups_uuid", "trg_groups_uuid_fill"),
    (
        "scheduled_jobs",
        "incarnation",
        "ix_scheduled_jobs_incarnation",
        "trg_scheduled_jobs_incarnation_fill",
    ),
)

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
        # Every pragma here is CONNECTION-SCOPED and resets on each new connection,
        # which is why they belong on ``connect`` rather than in a session or a
        # request scope: connections taken straight from the engine (init_db, the
        # scheduler's own sessions) must get them too.
        #
        # WAL improves read/write concurrency across the web + scheduler processes.
        # synchronous=NORMAL (with WAL) skips the per-commit fsync of the WAL, so
        # the scheduler's write-heavy scan jobs (thousands of upserts/run) don't
        # pay an fsync per row — only the periodic WAL checkpoint does. This is
        # connection-scoped, hence DATABASE-WIDE: it weakens durability for every
        # table on this file (users, PATs, scheduled_jobs, job_runs, …), not just
        # the recomputed scan tables. The trade is that a power loss — not an
        # app/OS crash — may drop the last un-checkpointed transaction; the DB
        # stays consistent (WAL autocheckpoint bounds the window), and only power
        # loss (never a crash) loses data.
        #
        # foreign_keys defaults to OFF in SQLite, so without this every
        # ``ondelete=`` in the models is decorative: a parent delete would leave
        # orphaned children (job_runs) and dangling references (alerts.job_id).
        # Associations whose parents declare an ORM ``cascade="all, delete-orphan"``
        # relationship were incidentally safe; the ones without it were not.
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA journal_size_limit=4194304")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA foreign_keys=ON")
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
    except Exception:  # noqa: BLE001 - retry once on multi-worker DDL race
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    if _is_sqlite:
        async with engine.begin() as conn:
            await conn.run_sync(_add_missing_columns)
    await _ensure_lock_rows()
    from app.crud.strategy_pool import migrate_legacy_pools

    await migrate_legacy_pools(async_session)


async def _ensure_lock_rows() -> None:
    """The single row ``trend_agent_locks`` (id 1) that agent-preset writes serialise on."""
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    try:
        async with engine.begin() as conn:
            await conn.execute(text(
                "INSERT INTO trend_agent_locks (id, n) SELECT 1, 0 "
                "WHERE NOT EXISTS (SELECT 1 FROM trend_agent_locks WHERE id = 1)"
            ))
    except IntegrityError:
        pass  # another process starting at the same moment inserted it first


def _add_missing_columns(conn) -> None:  # pragma: no cover - additive DDL glue
    """Apply additive column migrations create_all cannot perform on SQLite.

    ``create_all`` never ALTERs an existing table, so a column added to a model
    after the table already exists must be backfilled here. Each step is a
    nullable ``ADD COLUMN`` guarded by a presence check, making it idempotent.
    """
    additions = {
        "users": {
            "subject_id": "VARCHAR(36)",
        },
        "groups": {
            "uuid": "VARCHAR(36)",
        },
        "scheduled_jobs": {
            "run_requested_at": "DATETIME",
            "run_requested_by": "VARCHAR(255)",
            "run_requested_by_id": "INTEGER",
            "incarnation": "VARCHAR(36)",
        },
        "instruments": {"market": "VARCHAR(32)"},
        "strategies": {
            "pool_id": "INTEGER REFERENCES strategy_pools(id) ON DELETE RESTRICT",
            "category": "VARCHAR(64)",
        },
        "strategy_runs": {
            "run_kind": "VARCHAR(16)",
            "days_committed": "INTEGER",
            "committed_through": "DATE",
            "headline": "TEXT",
        },
        "ai_settings": {
            "max_tokens": "INTEGER NOT NULL DEFAULT 4096",
            "max_total_tool_calls": "INTEGER NOT NULL DEFAULT 40",
            "max_codes_across_calls": "INTEGER NOT NULL DEFAULT 500",
            "tool_wall_clock_seconds": "INTEGER NOT NULL DEFAULT 150",
        },
    }
    newly_added: set[tuple[str, str]] = set()
    for table, columns in additions.items():
        existing = {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}
        if not existing:
            continue
        for name, ddl_type in columns.items():
            if name not in existing:
                try:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl_type}")
                    newly_added.add((table, name))
                except OperationalError as exc:
                    # Another process starting at the same moment added it first.
                    if "duplicate column" not in str(exc):
                        raise

    # Backfill non-reusable identity columns, ensure unique indexes, and install
    # DB-level AFTER INSERT triggers so legacy/rollback writers also populate UUID4s.
    for table, col, index_name, trigger_name in _PRIMARY_IDENTITY_COLUMNS:
        existing_cols = {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}
        if col not in existing_cols:
            continue
        null_ids = [
            row[0]
            for row in conn.exec_driver_sql(f"SELECT id FROM {table} WHERE {col} IS NULL")
        ]
        if null_ids:
            logger.warning(
                "primary_db.identity_null_backfilled",
                table=table,
                column=col,
                count=len(null_ids),
                newly_added=(table, col) in newly_added,
            )
            for row_id in null_ids:
                conn.exec_driver_sql(
                    f"UPDATE {table} SET {col} = ? WHERE id = ? AND {col} IS NULL",
                    (str(uuid4()), row_id),
                )
        conn.exec_driver_sql(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} ON {table} ({col})"
        )
        conn.exec_driver_sql(
            f"CREATE TRIGGER IF NOT EXISTS {trigger_name} "
            f"AFTER INSERT ON {table} "
            f"WHEN NEW.{col} IS NULL "
            f"BEGIN "
            f"UPDATE {table} SET {col} = ({_SQLITE_UUID4_EXPR}) WHERE id = NEW.id; "
            f"END"
        )

    # create_all builds a model's indexes only with a new table; an added column needs its own.
    if conn.exec_driver_sql("PRAGMA table_info(strategies)").fetchall():
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_strategies_pool_id ON strategies (pool_id)")
    if conn.exec_driver_sql("PRAGMA table_info(alerts)").fetchall():
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_alerts_created_at_id ON alerts (created_at, id)")
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_alerts_read_at_created_at_id ON alerts (read_at, created_at, id)"
        )


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session() as session:
        yield session
