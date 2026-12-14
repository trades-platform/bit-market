"""Tests for the dedicated analytics SQLite database, primary-DB identity migration,
audited roster override script, and scheduler incarnation / intent fencing.

Covers openspec ``daily-indicator-snapshots`` Tasks 1.1-1.9, 2.1, and 6.4.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import sqlite3
import sys
import threading
import uuid
from contextlib import suppress
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import delete, select, text
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.schema import CreateIndex, CreateTable

from app.core.analytics_db import (
    ANALYTICS_SCHEMA_VERSION,
    DEFAULT_BUSY_TIMEOUT_MS,
    JOURNAL_SIZE_LIMIT_BYTES,
    AnalyticsAliasError,
    AnalyticsClosingError,
    AnalyticsDatabase,
    AnalyticsDbUnavailable,
    AnalyticsIncompatibleError,
    AnalyticsNotInitializedError,
    set_busy_timeout,
)
from app.core.config import Settings, get_settings
from app.core.database import Base, _add_missing_columns
from app.models.analytics import (
    AnalyticsMeta,
    DailyIndicator,
    DailyIndicatorRetryIntent,
)
from app.models.scheduled_job import JobRun, ScheduledJob
from scripts.indicator_roster_override import create_roster_override


def _sqlite_url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path.as_posix()}"


def _worker_init_analytics(analytics_path_str: str, barrier, out_queue) -> None:
    """Subprocess target for concurrent ``init_analytics_db()`` verification."""
    p = Path(analytics_path_str)
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(p),
        primary_url=_sqlite_url(p.parent / "primary.db"),
        rate_limit_db_path=str(p.parent / "rl.db"),
    )
    barrier.wait(timeout=15.0)

    async def _run() -> bool:
        ok = await db.init_analytics_db()
        await db.dispose_analytics_engine()
        return ok

    try:
        out_queue.put((asyncio.run(_run()), None))
    except Exception as exc:  # noqa: BLE001 - surfaced to parent assertion
        out_queue.put((False, f"{type(exc).__name__}: {exc}"))


# ---- Task 1.1: config validation --------------------------------------------


def test_config_analytics_defaults_and_validation(tmp_path: Path):
    base_kwargs = {
        "database_url": _sqlite_url(tmp_path / "primary.db"),
        "analytics_database_url": _sqlite_url(tmp_path / "analytics.db"),
        "rate_limit_db_path": str(tmp_path / "rate.db"),
    }
    s = Settings(**base_kwargs)
    assert s.daily_indicator_retention_days == 90
    assert s.daily_indicator_exchange_domains == ["cn_stock"]
    assert s.daily_indicator_roster_baseline == {}
    assert s.analytics_admins == []

    # Retention days bounds: [20, 400], no bools.
    for bad_days in (10, 19, 401, True):
        with pytest.raises(PydanticValidationError):
            Settings(**base_kwargs, daily_indicator_retention_days=bad_days)
    assert Settings(**base_kwargs, daily_indicator_retention_days=20).daily_indicator_retention_days == 20
    assert Settings(**base_kwargs, daily_indicator_retention_days=400).daily_indicator_retention_days == 400

    # Must be file-backed SQLite.
    for bad_url in (
        "postgresql+asyncpg://localhost/analytics",
        "sqlite+aiosqlite:///:memory:",
        "sqlite+aiosqlite://",
        "sqlite+aiosqlite:///file::memory:?uri=true",
    ):
        with pytest.raises(PydanticValidationError):
            Settings(**(base_kwargs | {"analytics_database_url": bad_url}))

    # Realpath collision with primary DB or rate-limit DB (direct & symlink).
    with pytest.raises(PydanticValidationError):
        Settings(**(base_kwargs | {"analytics_database_url": base_kwargs["database_url"]}))
    with pytest.raises(PydanticValidationError):
        Settings(**(base_kwargs | {"analytics_database_url": _sqlite_url(tmp_path / "rate.db")}))

    primary = tmp_path / "primary.db"
    primary.write_bytes(b"")
    symlink = tmp_path / "analytics-link.db"
    os.symlink(primary, symlink)
    with pytest.raises(PydanticValidationError):
        Settings(**(base_kwargs | {"analytics_database_url": _sqlite_url(symlink)}))

    # 'etf' exchange domain requires SSE & SZSE baselines.
    with pytest.raises(PydanticValidationError):
        Settings(**base_kwargs, daily_indicator_exchange_domains=["cn_stock", "etf"])
    with pytest.raises(PydanticValidationError):
        Settings(
            **base_kwargs,
            daily_indicator_exchange_domains=["etf"],
            daily_indicator_roster_baseline={"etf": {"SSE": 500}},
        )
    with pytest.raises(PydanticValidationError):
        Settings(
            **base_kwargs,
            daily_indicator_exchange_domains=["etf"],
            daily_indicator_roster_baseline={"etf": {"SSE": True, "SZSE": 400}},
        )
    ok_etf = Settings(
        **base_kwargs,
        daily_indicator_exchange_domains=["cn_stock", "etf"],
        daily_indicator_roster_baseline={"etf": {"SSE": 500, "SZSE": 400}},
    )
    assert ok_etf.daily_indicator_exchange_domains == ["cn_stock", "etf"]
    assert ok_etf.daily_indicator_roster_baseline == {"etf": {"SSE": 500, "SZSE": 400}}


# ---- Task 1.2 & 6.4: runtime PRAGMAs, version/WAL checks, aliases -----------


async def test_runtime_connection_pragmas_and_set_busy_timeout(tmp_path: Path):
    now = [1000.0]
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(tmp_path / "analytics.db"),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        clock=lambda: now[0],
        pool_size=1,
        max_overflow=0,
    )
    assert await db.init_analytics_db() is True

    async with db.analytics_session() as session:
        jm = (await session.execute(text("PRAGMA journal_mode"))).scalar_one()
        jsl = (await session.execute(text("PRAGMA journal_size_limit"))).scalar_one()
        sync = (await session.execute(text("PRAGMA synchronous"))).scalar_one()
        bt = (await session.execute(text("PRAGMA busy_timeout"))).scalar_one()
        fk = (await session.execute(text("PRAGMA foreign_keys"))).scalar_one()
        uv = (await session.execute(text("PRAGMA user_version"))).scalar_one()

        assert jm.lower() == "wal"
        assert jsl == JOURNAL_SIZE_LIMIT_BYTES
        assert sync == 1  # NORMAL
        assert bt == DEFAULT_BUSY_TIMEOUT_MS
        assert fk == 1
        assert uv == ANALYTICS_SCHEMA_VERSION

        # Tighten busy_timeout to remaining deadline and verify.
        applied = await set_busy_timeout(session, now[0] + 1.25, clock=lambda: now[0])
        assert applied == 1250
        assert (await session.execute(text("PRAGMA busy_timeout"))).scalar_one() == 1250

        # Past deadline floors at 0.
        assert await set_busy_timeout(session, now[0] - 5.0, clock=lambda: now[0]) == 0
        assert (await session.execute(text("PRAGMA busy_timeout"))).scalar_one() == 0

    # Next checkout on the same pooled connection resets busy_timeout to 30000.
    async with db.analytics_session() as session:
        assert (await session.execute(text("PRAGMA busy_timeout"))).scalar_one() == DEFAULT_BUSY_TIMEOUT_MS

    assert await db.dispose_analytics_engine() is True


async def test_runtime_connect_rejects_newer_user_version_without_modifying_file(tmp_path: Path):
    db_path = tmp_path / "future.db"
    # Create a rollback-journal DB with a newer user_version and sentinel row.
    raw = sqlite3.connect(str(db_path))
    raw.execute("PRAGMA journal_mode=DELETE")
    raw.execute("CREATE TABLE sentinel (v INT)")
    raw.execute("INSERT INTO sentinel VALUES (42)")
    raw.execute(f"PRAGMA user_version = {ANALYTICS_SCHEMA_VERSION + 2}")
    raw.commit()
    raw.close()

    before = db_path.read_bytes()

    # 1. init_analytics_db() fails closed via read-only preflight; bytes unchanged.
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await db.init_analytics_db() is False
    assert db.unavailable_code == "analytics_incompatible"
    with pytest.raises(AnalyticsDbUnavailable) as exc_info:
        async with db.analytics_session():
            pass
    assert exc_info.value.status_code == 503
    assert db_path.read_bytes() == before
    assert not Path(f"{db_path}-wal").exists()

    # 2. Runtime connect hook on an already-constructed engine ALSO rejects
    # newer user_version without altering a single byte of the file.
    engine = db._build_engine(db_path)
    try:
        with pytest.raises(AnalyticsIncompatibleError) as conn_exc:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        assert conn_exc.value.status_code == 503
        assert conn_exc.value.code == "analytics_incompatible"
    finally:
        await engine.dispose()

    assert db_path.read_bytes() == before
    assert not Path(f"{db_path}-wal").exists()


async def test_runtime_connect_rejects_non_wal_journal_mode_without_modifying_file(tmp_path: Path):
    db_path = tmp_path / "nonwal.db"
    raw = sqlite3.connect(str(db_path))
    raw.execute("PRAGMA journal_mode=DELETE")
    raw.execute("CREATE TABLE t (id INT)")
    raw.execute(f"PRAGMA user_version = {ANALYTICS_SCHEMA_VERSION}")
    raw.commit()
    raw.close()

    before = db_path.read_bytes()

    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    engine = db._build_engine(db_path)
    try:
        with pytest.raises(AnalyticsNotInitializedError) as exc_info:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        assert exc_info.value.status_code == 503
        assert exc_info.value.code == "analytics_not_initialized"
    finally:
        await engine.dispose()

    assert db_path.read_bytes() == before
    check = sqlite3.connect(str(db_path))
    try:
        assert check.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    finally:
        check.close()


async def test_alias_check_refuses_symlinks_and_hardlinks(tmp_path: Path):
    primary = tmp_path / "primary.db"
    rate_limit = tmp_path / "rate.db"
    primary.write_bytes(b"primary")
    rate_limit.write_bytes(b"rate")

    sym_primary = tmp_path / "sym-primary.db"
    os.symlink(primary, sym_primary)
    hard_primary = tmp_path / "hard-primary.db"
    os.link(primary, hard_primary)
    hard_rl = tmp_path / "hard-rate.db"
    os.link(rate_limit, hard_rl)

    for aliased in (sym_primary, hard_primary, hard_rl):
        db = AnalyticsDatabase(
            analytics_url=_sqlite_url(aliased),
            primary_url=_sqlite_url(primary),
            rate_limit_db_path=str(rate_limit),
        )
        with pytest.raises(AnalyticsAliasError):
            await db.init_analytics_db()


def test_two_subprocesses_concurrent_init_analytics_db(tmp_path: Path):
    analytics_path = tmp_path / "concurrent-analytics.db"
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    out_queue = ctx.Queue()
    procs = [
        ctx.Process(
            target=_worker_init_analytics,
            args=(str(analytics_path), barrier, out_queue),
        )
        for _ in range(2)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=30.0)
        if p.is_alive():  # pragma: no cover - safety net
            p.terminate()
            p.join(timeout=5.0)
            pytest.fail("concurrent init_analytics_db subprocess timed out")
        assert p.exitcode == 0
    results = [out_queue.get(timeout=5.0) for _ in range(2)]
    assert results == [(True, None), (True, None)]

    # Verify schema, WITHOUT ROWID tables, partial indexes, WAL, user_version, meta.
    conn = sqlite3.connect(str(analytics_path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == ANALYTICS_SCHEMA_VERSION
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

        tables = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        expected_tables = {
            "daily_indicators",
            "daily_indicator_day_stats",
            "daily_indicator_settled_covered",
            "daily_indicator_runs",
            "daily_indicator_run_members",
            "daily_indicator_retry_intents",
            "daily_indicator_roster_overrides",
            "analytics_meta",
            "analytics_locks",
        }
        assert expected_tables.issubset(tables.keys())

        # Verify 19 columns on daily_indicators and WITHOUT ROWID on the 4 tables.
        di_cols = conn.execute("PRAGMA table_info(daily_indicators)").fetchall()
        assert len(di_cols) == 19
        assert len(DailyIndicator.__table__.columns) == 19
        for without_rowid_tbl in (
            "daily_indicators",
            "daily_indicator_day_stats",
            "daily_indicator_settled_covered",
            "daily_indicator_run_members",
        ):
            assert "WITHOUT ROWID" in tables[without_rowid_tbl].upper()

        indexes = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"
            ).fetchall()
        }
        assert "ix_day_stats_settled" in indexes
        assert "WHERE provisional_rows = 0 AND reconciled_rows > 0" in indexes["ix_day_stats_settled"]
        assert "uq_retry_intents_open_run_kind" in indexes
        assert "UNIQUE" in indexes["uq_retry_intents_open_run_kind"].upper()
        assert "uq_roster_overrides_pending" in indexes
        assert "UNIQUE" in indexes["uq_roster_overrides_pending"].upper()

        rev = conn.execute(
            "SELECT value FROM analytics_meta WHERE key = 'snapshot_revision'"
        ).fetchone()
        assert rev == (0,)
    finally:
        conn.close()


async def test_degraded_startup_and_throttled_recovery(tmp_path: Path):
    locked_dir = tmp_path / "unwritable"
    locked_dir.mkdir()
    locked_dir.chmod(0o555)
    now = [0.0]

    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(locked_dir / "analytics.db"),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        retry_cooldown_s=30.0,
        clock=lambda: now[0],
    )
    try:
        # t=0: unwritable dir -> degraded (returns False, does not crash).
        assert await db.init_analytics_db() is False
        assert db.is_available is False
        with pytest.raises(AnalyticsDbUnavailable) as exc0:
            async with db.analytics_session():
                pass
        assert exc0.value.status_code == 503

        # t=10: directory becomes writable, still within 30s cooldown -> 503.
        locked_dir.chmod(0o755)
        now[0] = 10.0
        with pytest.raises(AnalyticsDbUnavailable) as exc10:
            async with db.analytics_session():
                pass
        assert exc10.value.status_code == 503

        now[0] = 29.9
        assert await db.ensure_available() is False

        # t=30: cooldown elapsed -> automatic recovery without restart!
        now[0] = 30.0
        async with db.analytics_session() as session:
            assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
        assert db.is_available is True
    finally:
        locked_dir.chmod(0o755)
        await db.dispose_analytics_engine()


async def test_drain_normal_cancel_and_skip_dispose(tmp_path: Path, monkeypatch):
    # Case A: Normal drain waits for active session and rejects new sessions with 503.
    db_a = AnalyticsDatabase(
        analytics_url=_sqlite_url(tmp_path / "drain-a.db"),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await db_a.init_analytics_db() is True
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _holder_a():
        async with db_a.analytics_session() as s:
            await s.execute(text("SELECT 1"))
            entered.set()
            await release.wait()

    t_a = asyncio.create_task(_holder_a())
    await entered.wait()
    dispose_task = asyncio.create_task(db_a.dispose_analytics_engine(drain_timeout_s=2.0))
    await asyncio.sleep(0.02)

    # New session while draining gets 503 AnalyticsClosingError immediately.
    with pytest.raises(AnalyticsClosingError) as closing_exc:
        async with db_a.analytics_session():
            pass
    assert closing_exc.value.status_code == 503

    release.set()
    await t_a
    assert await dispose_task is True

    # Case B: Drain timeout cancels holding task; once cancelled, engine disposes.
    db_b = AnalyticsDatabase(
        analytics_url=_sqlite_url(tmp_path / "drain-b.db"),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await db_b.init_analytics_db() is True
    entered_b = asyncio.Event()
    cancelled_b = False

    async def _holder_b():
        nonlocal cancelled_b
        try:
            async with db_b.analytics_session():
                entered_b.set()
                await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled_b = True
            raise

    t_b = asyncio.create_task(_holder_b())
    await entered_b.wait()
    assert await db_b.dispose_analytics_engine(drain_timeout_s=0.05, cancel_wait_s=1.0) is True
    with pytest.raises(asyncio.CancelledError):
        await t_b
    assert cancelled_b is True

    # Case C: Task resists cancellation beyond cancel_wait -> dispose() MUST be skipped.
    db_c = AnalyticsDatabase(
        analytics_url=_sqlite_url(tmp_path / "drain-c.db"),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await db_c.init_analytics_db() is True
    entered_c = asyncio.Event()
    finally_release_c = asyncio.Event()

    async def _stubborn_holder():
        async with db_c.analytics_session():
            entered_c.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await finally_release_c.wait()

    t_c = asyncio.create_task(_stubborn_holder())
    try:
        await entered_c.wait()
        target_engine = db_c.engine
        assert target_engine is not None
        orig_dispose = type(target_engine).dispose
        dispose_calls: list[object] = []

        async def _spy_dispose(self, *args, **kwargs):
            if self is target_engine:
                dispose_calls.append(self)
            return await orig_dispose(self, *args, **kwargs)

        monkeypatch.setattr(type(target_engine), "dispose", _spy_dispose)

        disposed = await db_c.dispose_analytics_engine(drain_timeout_s=0.05, cancel_wait_s=0.08)
        assert disposed is False
        assert dispose_calls == []
    finally:
        finally_release_c.set()
        await t_c
    # Clean up the engine now that the test task released its session.
    assert await db_c.dispose_analytics_engine(drain_timeout_s=1.0) is True


# ---- T-76 regression tests --------------------------------------------------


async def test_uri_file_without_uri_true_rejected_and_sqlite_scheme_normalized(tmp_path: Path):
    primary = tmp_path / "primary.db"
    rate = tmp_path / "rate.db"
    analytics = tmp_path / "analytics-sync-scheme.db"
    base_kwargs = {
        "database_url": _sqlite_url(primary),
        "rate_limit_db_path": str(rate),
    }

    # file: without ?uri=true MUST be rejected in both Settings and init_analytics_db.
    bad_file_url = f"sqlite+aiosqlite:///file:{analytics.as_posix()}"
    with pytest.raises(PydanticValidationError):
        Settings(**base_kwargs, analytics_database_url=bad_file_url)
    bad_db = AnalyticsDatabase(
        analytics_url=bad_file_url,
        primary_url=_sqlite_url(primary),
        rate_limit_db_path=str(rate),
    )
    with pytest.raises(AnalyticsAliasError):
        await bad_db.init_analytics_db()

    # Disallowed query options and unsupported sync drivers rejected.
    for bad in (
        f"sqlite+aiosqlite:///{analytics.as_posix()}?mode=ro",
        f"sqlite+aiosqlite:///file:{analytics.as_posix()}?uri=true&mode=ro",
        f"sqlite+pysqlite:///{analytics.as_posix()}",
    ):
        with pytest.raises(PydanticValidationError):
            Settings(**base_kwargs, analytics_database_url=bad)

    # file: WITH ?uri=true resolves identically for alias check, migration, and engine.
    with pytest.raises(PydanticValidationError):
        Settings(
            **base_kwargs,
            analytics_database_url=f"sqlite+aiosqlite:///file:{primary.as_posix()}?uri=true",
        )
    uri_target = tmp_path / "uri-ok.db"
    uri_url = f"sqlite+aiosqlite:///file:{uri_target.as_posix()}?uri=true"
    assert Settings(**base_kwargs, analytics_database_url=uri_url).analytics_database_url == uri_url
    uri_db = AnalyticsDatabase(
        analytics_url=uri_url,
        primary_url=_sqlite_url(primary),
        rate_limit_db_path=str(rate),
    )
    assert await uri_db.init_analytics_db() is True
    try:
        async with uri_db.analytics_session() as s:
            db_file = (await s.execute(text("PRAGMA database_list"))).fetchone()[2]
            assert os.path.realpath(db_file) == os.path.realpath(uri_target)
    finally:
        await uri_db.dispose_analytics_engine()

    # Plain sqlite:///... (without +aiosqlite) validates AND runs cleanly without InvalidRequestError.
    sync_url = f"sqlite:///{analytics.as_posix()}"
    assert Settings(**base_kwargs, analytics_database_url=sync_url).analytics_database_url == sync_url
    sync_db = AnalyticsDatabase(
        analytics_url=sync_url,
        primary_url=_sqlite_url(primary),
        rate_limit_db_path=str(rate),
    )
    assert await sync_db.init_analytics_db() is True
    try:
        async with sync_db.analytics_session() as s:
            assert (await s.execute(text("SELECT 1"))).scalar_one() == 1
            db_file = (await s.execute(text("PRAGMA database_list"))).fetchone()[2]
            assert os.path.realpath(db_file) == os.path.realpath(analytics)
    finally:
        await sync_db.dispose_analytics_engine()

    # RFC 8089 file://localhost/... authority: primary alias MUST be detected,
    # non-local authorities MUST be rejected, valid localhost URI opens exact file.
    primary_localhost_url = f"sqlite+aiosqlite:///file://localhost{primary.as_posix()}?uri=true"
    with pytest.raises(PydanticValidationError):
        Settings(
            database_url=primary_localhost_url,
            analytics_database_url=_sqlite_url(primary),
            rate_limit_db_path=str(rate),
        )
    alias_localhost_db = AnalyticsDatabase(
        analytics_url=_sqlite_url(primary),
        primary_url=primary_localhost_url,
        rate_limit_db_path=str(rate),
    )
    with pytest.raises(AnalyticsAliasError):
        await alias_localhost_db.init_analytics_db()

    # Case-insensitive LOCALHOST and empty-authority file:///... aliases caught too.
    with pytest.raises(PydanticValidationError):
        Settings(
            database_url=f"sqlite+aiosqlite:///file://LOCALHOST{primary.as_posix()}?uri=true",
            analytics_database_url=_sqlite_url(primary),
            rate_limit_db_path=str(rate),
        )
    with pytest.raises(PydanticValidationError):
        Settings(
            database_url=f"sqlite+aiosqlite:///file://{primary.as_posix()}?uri=true",
            analytics_database_url=_sqlite_url(primary),
            rate_limit_db_path=str(rate),
        )

    # Non-local authority (file://otherhost/...) rejected for analytics DB.
    for remote_host in ("otherhost", "127.0.0.1"):
        remote_url = f"sqlite+aiosqlite:///file://{remote_host}{analytics.as_posix()}?uri=true"
        with pytest.raises(PydanticValidationError):
            Settings(**base_kwargs, analytics_database_url=remote_url)
        remote_db = AnalyticsDatabase(
            analytics_url=remote_url,
            primary_url=_sqlite_url(primary),
            rate_limit_db_path=str(rate),
        )
        with pytest.raises(AnalyticsAliasError):
            await remote_db.init_analytics_db()

    # Valid non-aliased file://localhost/... opens the exact physical file.
    lh_target = tmp_path / "localhost-uri.db"
    lh_url = f"sqlite+aiosqlite:///file://localhost{lh_target.as_posix()}?uri=true"
    lh_db = AnalyticsDatabase(
        analytics_url=lh_url,
        primary_url=_sqlite_url(primary),
        rate_limit_db_path=str(rate),
    )
    assert await lh_db.init_analytics_db() is True
    try:
        async with lh_db.analytics_session() as s:
            db_file = (await s.execute(text("PRAGMA database_list"))).fetchone()[2]
            assert os.path.realpath(db_file) == os.path.realpath(lh_target)
    finally:
        await lh_db.dispose_analytics_engine()

    # SQLite URI #fragment and duplicate-uri handling: verify with REAL unmodified
    # SQLAlchemy create_async_engine + PRAGMA database_list that every primary URL
    # SQLAlchemy opens onto ``primary`` is rejected by alias validation.
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core.config import sqlite_url_to_path

    for real_primary_url in (
        f"sqlite+aiosqlite:///file://{primary.as_posix()}#frag?uri=true",
        f"sqlite+aiosqlite:///file://localhost{primary.as_posix()}#frag?uri=true",
        f"sqlite+aiosqlite:///file://{primary.as_posix()}#frag?uri=true&uri=false",
        f"sqlite+aiosqlite:///file://{primary.as_posix()}#frag?uri=false&uri=true",
    ):
        probe_eng = create_async_engine(real_primary_url)
        try:
            async with probe_eng.connect() as conn:
                opened = (await conn.execute(text("PRAGMA database_list"))).fetchone()[2]
            assert os.path.realpath(opened) == os.path.realpath(primary)
        finally:
            await probe_eng.dispose()

        with pytest.raises(PydanticValidationError):
            Settings(
                database_url=real_primary_url,
                analytics_database_url=_sqlite_url(primary),
                rate_limit_db_path=str(rate),
            )
        frag_alias_db = AnalyticsDatabase(
            analytics_url=_sqlite_url(primary),
            primary_url=real_primary_url,
            rate_limit_db_path=str(rate),
        )
        with pytest.raises(AnalyticsAliasError):
            await frag_alias_db.init_analytics_db()

    # Duplicate/ambiguous uri params and raw ?uri=true#frag (which SQLAlchemy itself
    # refuses with ValueError: "String is not true/false: 'true#frag'") are rejected
    # for analytics_database_url, and sqlite_url_to_path agrees with SQLAlchemy.
    raw_bad_frag_url = f"sqlite+aiosqlite:///file://{primary.as_posix()}?uri=true#frag"
    assert sqlite_url_to_path(raw_bad_frag_url) is None
    with pytest.raises(ValueError, match="true/false"):
        probe_bad = create_async_engine(raw_bad_frag_url)
        try:
            async with probe_bad.connect():
                pass
        finally:
            await probe_bad.dispose()

    for bad_analytics_url in (
        f"sqlite+aiosqlite:///file://{primary.as_posix()}#frag?uri=true",
        raw_bad_frag_url,
        f"sqlite+aiosqlite:///file://{analytics.as_posix()}#frag?uri=true&uri=false",
        f"sqlite+aiosqlite:///file://{analytics.as_posix()}?uri=true&uri=false",
    ):
        with pytest.raises(PydanticValidationError):
            Settings(
                database_url=_sqlite_url(primary),
                analytics_database_url=bad_analytics_url,
                rate_limit_db_path=str(rate),
            )

    # Non-aliased file:///path#frag?uri=true opens /path (matching PRAGMA database_list);
    # percent-encoded %23 stays a literal '#' in the filename.
    frag_target = tmp_path / "frag-target.db"
    frag_db = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///file://{frag_target.as_posix()}#section?uri=true",
        primary_url=_sqlite_url(primary),
        rate_limit_db_path=str(rate),
    )
    assert await frag_db.init_analytics_db() is True
    try:
        async with frag_db.analytics_session() as s:
            db_file = (await s.execute(text("PRAGMA database_list"))).fetchone()[2]
            assert os.path.realpath(db_file) == os.path.realpath(frag_target)
    finally:
        await frag_db.dispose_analytics_engine()

    lit_hash_target = tmp_path / "lit#hash.db"
    lit_hash_db = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///file://{tmp_path.as_posix()}/lit%23hash.db?uri=true",
        primary_url=_sqlite_url(primary),
        rate_limit_db_path=str(rate),
    )
    assert await lit_hash_db.init_analytics_db() is True
    try:
        async with lit_hash_db.analytics_session() as s:
            db_file = (await s.execute(text("PRAGMA database_list"))).fetchone()[2]
            assert os.path.realpath(db_file) == os.path.realpath(lit_hash_target)
    finally:
        await lit_hash_db.dispose_analytics_engine()


async def test_percent_ff_hardlink_and_percent_00_nul_truncation_alias_detection(tmp_path: Path):
    """Non-UTF-8 percent-escaped bytes (%FF) and C-string %00 truncation in SQLite
    URIs MUST match the exact OS file/inode SQLite opens for alias detection, and
    analytics_database_url itself MUST reject %00, raw NUL, and undecodable %FF."""
    from sqlalchemy.ext.asyncio import create_async_engine

    rate = tmp_path / "rate.db"
    analytics_target = tmp_path / "analytics-target.db"
    analytics_target.write_bytes(b"")

    # Create a real raw-0xff hardlink and symlink to analytics_target.
    hl_ff_bytes = os.fsencode(tmp_path) + b"/hl_" + b"\xff" + b".db"
    sym_ff_bytes = os.fsencode(tmp_path) + b"/sym_" + b"\xff" + b".db"
    os.link(os.fsencode(analytics_target), hl_ff_bytes)
    os.symlink(os.fsencode(analytics_target), sym_ff_bytes)

    primary_hl_ff_url = f"sqlite+aiosqlite:///file://{tmp_path.as_posix()}/hl_%FF.db?uri=true"
    primary_sym_ff_url = f"sqlite+aiosqlite:///file://{tmp_path.as_posix()}/sym_%FF.db?uri=true"
    primary_nul_url = (
        f"sqlite+aiosqlite:///file://{analytics_target.as_posix()}%00ignored.db?uri=true"
    )

    # Confirm an unmodified SQLAlchemy engine with %FF actually hits analytics_target's inode.
    probe_ff = create_async_engine(primary_hl_ff_url)
    try:
        async with probe_ff.begin() as conn:
            await conn.execute(text("CREATE TABLE ff_probe (id INT)"))
    finally:
        await probe_ff.dispose()
    assert analytics_target.stat().st_size > 0

    # Confirm an unmodified SQLAlchemy engine with %00 truncates and opens analytics_target.
    probe_nul = create_async_engine(primary_nul_url)
    try:
        async with probe_nul.connect() as conn:
            opened = (await conn.execute(text("PRAGMA database_list"))).fetchone()[2]
        assert os.path.realpath(opened) == os.path.realpath(analytics_target)
    finally:
        await probe_nul.dispose()

    # 1. %FF hardlink primary -> caught by inode alias check (AnalyticsAliasError).
    db_hl_ff = AnalyticsDatabase(
        analytics_url=_sqlite_url(analytics_target),
        primary_url=primary_hl_ff_url,
        rate_limit_db_path=str(rate),
    )
    with pytest.raises(AnalyticsAliasError):
        await db_hl_ff.init_analytics_db()

    # 2. %FF symlink primary -> caught by realpath check in Settings AND init_analytics_db.
    with pytest.raises(PydanticValidationError):
        Settings(
            database_url=primary_sym_ff_url,
            analytics_database_url=_sqlite_url(analytics_target),
            rate_limit_db_path=str(rate),
        )
    db_sym_ff = AnalyticsDatabase(
        analytics_url=_sqlite_url(analytics_target),
        primary_url=primary_sym_ff_url,
        rate_limit_db_path=str(rate),
    )
    with pytest.raises(AnalyticsAliasError):
        await db_sym_ff.init_analytics_db()

    # 3. %00 truncated primary -> caught as alias (AnalyticsAliasError, NEVER raw ValueError).
    with pytest.raises(PydanticValidationError):
        Settings(
            database_url=primary_nul_url,
            analytics_database_url=_sqlite_url(analytics_target),
            rate_limit_db_path=str(rate),
        )
    db_nul = AnalyticsDatabase(
        analytics_url=_sqlite_url(analytics_target),
        primary_url=primary_nul_url,
        rate_limit_db_path=str(rate),
    )
    with pytest.raises(AnalyticsAliasError):
        await db_nul.init_analytics_db()

    # 4. analytics_database_url rejects %00, raw NUL, and undecodable %FF; raw NUL
    #    in rate_limit_db_path raises AnalyticsAliasError (never raw ValueError).
    other = tmp_path / "other.db"
    for bad_analytics in (
        f"sqlite+aiosqlite:///file://{other.as_posix()}%00tail.db?uri=true",
        f"sqlite+aiosqlite:///file://{tmp_path.as_posix()}/bad_%FF.db?uri=true",
        f"sqlite+aiosqlite:///{other.as_posix()}\x00tail.db",
    ):
        with pytest.raises(PydanticValidationError):
            Settings(
                database_url=_sqlite_url(tmp_path / "primary.db"),
                analytics_database_url=bad_analytics,
                rate_limit_db_path=str(rate),
            )
        bad_db = AnalyticsDatabase(
            analytics_url=bad_analytics,
            primary_url=_sqlite_url(tmp_path / "primary.db"),
            rate_limit_db_path=str(rate),
        )
        with pytest.raises(AnalyticsAliasError):
            await bad_db.init_analytics_db()

    nul_rl_db = AnalyticsDatabase(
        analytics_url=_sqlite_url(other),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=f"{rate.as_posix()}\x00bad",
    )
    with pytest.raises(AnalyticsAliasError):
        await nul_rl_db.init_analytics_db()


@pytest.mark.parametrize("with_shm", [True, False], ids=["with-shm", "crash-no-shm"])
async def test_newer_version_wal_with_uncheckpointed_wal_bytes_untouched(
    tmp_path: Path, with_shm: bool
):
    """A newer-version WAL DB with an uncheckpointed -wal (crash-left or live)
    MUST be rejected without modifying a single byte of .db, -wal, or -shm."""
    src = tmp_path / "src.db"
    c1 = sqlite3.connect(str(src))
    c1.execute("PRAGMA journal_mode=WAL")
    c1.execute("CREATE TABLE sentinel (payload TEXT)")
    c1.execute(f"PRAGMA user_version = {ANALYTICS_SCHEMA_VERSION}")
    c1.commit()
    # Hold a reader open so writes stay uncheckpointed in -wal.
    c2 = sqlite3.connect(str(src))
    c2.execute("SELECT * FROM sentinel").fetchall()
    c1.execute("PRAGMA wal_autocheckpoint = 0")
    c1.execute("INSERT INTO sentinel VALUES (?)", ("x" * 16_000,))
    c1.execute(f"PRAGMA user_version = {ANALYTICS_SCHEMA_VERSION + 2}")
    c1.commit()

    target = tmp_path / f"crash_{'shm' if with_shm else 'noshm'}.db"
    for suffix in ("", "-wal", "-shm"):
        src_f = Path(f"{src}{suffix}")
        if src_f.exists() and (suffix != "-shm" or with_shm):
            Path(f"{target}{suffix}").write_bytes(src_f.read_bytes())
    c2.close()
    c1.close()

    def _snapshot(p: Path) -> dict[str, bytes | None]:
        return {
            suf: (Path(f"{p}{suf}").read_bytes() if Path(f"{p}{suf}").exists() else None)
            for suf in ("", "-wal", "-shm")
        }

    before = _snapshot(target)
    assert before["-wal"] is not None and len(before["-wal"]) > 16_000
    assert (before["-shm"] is not None) is with_shm

    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(target),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )

    # 1. init_analytics_db() rejects without modifying .db, -wal, or -shm.
    assert await db.init_analytics_db() is False
    assert db.unavailable_code == "analytics_incompatible"
    assert _snapshot(target) == before

    # 2. Runtime engine connect rejects BEFORE opening a R/W handle; zero mutation.
    engine = db._build_engine(target)
    try:
        with pytest.raises(AnalyticsIncompatibleError) as exc_info:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        assert exc_info.value.status_code == 503
        assert exc_info.value.code == "analytics_incompatible"
    finally:
        await engine.dispose()

    assert _snapshot(target) == before


async def test_recovery_coordinated_with_drain_and_immediate_503_during_recovery(
    tmp_path: Path, monkeypatch
):
    locked_dir = tmp_path / "degraded"
    locked_dir.mkdir()
    locked_dir.chmod(0o555)
    now = [0.0]

    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(locked_dir / "analytics.db"),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        retry_cooldown_s=30.0,
        clock=lambda: now[0],
    )
    try:
        assert await db.init_analytics_db() is False
        locked_dir.chmod(0o755)
        now[0] = 30.0

        entered_migrate = threading.Event()
        release_migrate = threading.Event()
        orig_migrate = db._migrate_sync

        def _gated_migrate(abs_path: Path) -> None:
            entered_migrate.set()
            release_migrate.wait(timeout=10.0)
            orig_migrate(abs_path)

        monkeypatch.setattr(db, "_migrate_sync", _gated_migrate)

        async def _caller_1() -> None:
            async with db.analytics_session():
                pass

        t1 = asyncio.create_task(_caller_1())
        # Wait until Caller 1 is inside the recovery migration thread.
        for _ in range(100):
            if entered_migrate.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered_migrate.is_set()

        # Concurrent Caller 2 gets IMMEDIATE 503 instead of blocking behind Caller 1.
        with pytest.raises(AnalyticsDbUnavailable) as fast_exc:
            async with asyncio.timeout(0.2):
                async with db.analytics_session():
                    pass
        assert fast_exc.value.status_code == 503

        # Start shutdown drain while recovery is still pending.
        dispose_task = asyncio.create_task(db.dispose_analytics_engine(drain_timeout_s=2.0))
        await asyncio.sleep(0.05)
        # Drain MUST wait for pending recovery (not return early!).
        assert not dispose_task.done()

        # Let recovery finish: it must see _closing, NOT revive _closing, NOT admit sessions.
        release_migrate.set()
        with pytest.raises(AnalyticsClosingError):
            await t1
        assert await dispose_task is True
        assert db.is_available is False
        assert db.unavailable_code == "analytics_closing"
        with pytest.raises(AnalyticsClosingError):
            async with db.analytics_session():
                pass
    finally:
        locked_dir.chmod(0o755)


async def test_drain_cancel_inside_session_close_unregisters_holder(tmp_path: Path, monkeypatch):
    """Cancellation while paused inside session.close() with a real SQLite writer
    lock held MUST NOT unregister before releasing the connection/lock, and MUST
    skip dispose (return False) if the real AsyncSession.close itself stays stuck."""
    from sqlalchemy.ext.asyncio import AsyncSession

    # Subtest A: wrapper pauses before calling real close (NO finally: orig_close
    # in the test!). Cleanup must force-close the underlying session so the write
    # lock is genuinely released before dispose returns True.
    db_path = tmp_path / "cancel-in-close.db"
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await db.init_analytics_db() is True

    in_close = asyncio.Event()

    async def _holder():
        async with db.analytics_session() as session:
            # Acquire a real SQLite writer lock on the checked-out connection.
            await session.execute(text("BEGIN IMMEDIATE"))
            await session.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('lock_test', 1)")
            )

            async def _paused_close():
                in_close.set()
                await asyncio.sleep(60)  # intentionally does NOT call orig_close on cancel

            session.close = _paused_close  # type: ignore[method-assign]

    holder_task = asyncio.create_task(_holder())
    await in_close.wait()
    assert db.active_session_count == 1

    disposed = await db.dispose_analytics_engine(drain_timeout_s=0.05, cancel_wait_s=1.0)
    assert disposed is True
    assert db.active_session_count == 0
    with pytest.raises(asyncio.CancelledError):
        await holder_task

    # Prove the SQLite writer lock was genuinely released (busy_timeout=0 succeeds).
    probe = sqlite3.connect(str(db_path), timeout=0.0, isolation_level=None)
    try:
        probe.execute("PRAGMA busy_timeout = 0")
        probe.execute("BEGIN IMMEDIATE")
        # Uncommitted insert from the cancelled session must have been rolled back.
        row = probe.execute(
            "SELECT value FROM analytics_meta WHERE key = 'lock_test'"
        ).fetchone()
        assert row is None
        probe.execute("ROLLBACK")
    finally:
        probe.close()

    # Subtest B: real AsyncSession.close itself is stalled past cancel_wait_s ->
    # token stays registered, dispose returns False and skips engine.dispose().
    db2_path = tmp_path / "cancel-in-real-close.db"
    db2 = AnalyticsDatabase(
        analytics_url=_sqlite_url(db2_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await db2.init_analytics_db() is True
    in_real_close = asyncio.Event()
    release_real_close = asyncio.Event()
    orig_cls_close = AsyncSession.close
    target_session_holder: list[AsyncSession] = []

    async def _stalled_cls_close(self):
        if target_session_holder and self is target_session_holder[0]:
            in_real_close.set()
            await release_real_close.wait()
        return await orig_cls_close(self)

    monkeypatch.setattr(AsyncSession, "close", _stalled_cls_close)

    async def _holder2():
        async with db2.analytics_session() as session:
            target_session_holder.append(session)
            await session.execute(text("BEGIN IMMEDIATE"))

    h2 = asyncio.create_task(_holder2())
    await in_real_close.wait()
    target_engine2 = db2.engine
    assert target_engine2 is not None
    orig_eng_dispose = type(target_engine2).dispose
    eng_dispose_calls: list[object] = []

    async def _spy_eng_dispose(self, *args, **kwargs):
        if self is target_engine2:
            eng_dispose_calls.append(self)
        return await orig_eng_dispose(self, *args, **kwargs)

    monkeypatch.setattr(type(target_engine2), "dispose", _spy_eng_dispose)

    try:
        disposed2 = await db2.dispose_analytics_engine(drain_timeout_s=0.05, cancel_wait_s=0.08)
        assert disposed2 is False
        assert db2.active_session_count == 1
        assert eng_dispose_calls == []
    finally:
        release_real_close.set()
        with pytest.raises(asyncio.CancelledError):
            await h2
        # Allow the tracked cleanup task to finish closing the underlying session.
        for _ in range(50):
            if db2.active_session_count == 0:
                break
            await asyncio.sleep(0.01)
    assert db2.active_session_count == 0
    assert await db2.dispose_analytics_engine(drain_timeout_s=1.0) is True


async def test_drain_waits_and_aborts_migration_worker_blocked_on_begin_immediate(
    tmp_path: Path, monkeypatch
):
    """A migration worker blocked on a real SQLite writer during BEGIN IMMEDIATE
    must abort on dispose and never write schema/version/WAL after shutdown;
    if a worker thread stays alive past deadlines, dispose MUST return False."""
    db_path = tmp_path / "blocked-migrate.db"
    # Pre-create an empty v0 DELETE-mode DB and hold a real BEGIN IMMEDIATE write lock.
    blocker = sqlite3.connect(str(db_path), isolation_level=None)
    blocker.execute("PRAGMA journal_mode=DELETE")
    blocker.execute("CREATE TABLE pre_existing (id INT)")
    blocker.execute("BEGIN IMMEDIATE")

    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    try:
        init_task = asyncio.create_task(db.init_analytics_db())
        # Wait until the migration worker thread has opened rw_conn and is blocked on BEGIN IMMEDIATE.
        for _ in range(100):
            with db._migrate_state_lock:
                if db._active_migrate_conns:
                    break
            await asyncio.sleep(0.01)
        with db._migrate_state_lock:
            assert len(db._active_migrate_conns) == 1

        # Shutdown while external writer still holds the lock: cancellable BEGIN IMMEDIATE
        # aborts promptly, worker exits, and dispose returns True.
        disposed = await db.dispose_analytics_engine(drain_timeout_s=1.0, cancel_wait_s=1.0)
        assert disposed is True
        assert await init_task is False
        with db._migrate_state_lock:
            assert not db._active_migrate_threads
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()

    # After the blocker releases, verify the migration NEVER wrote schema, user_version, or WAL.
    verify = sqlite3.connect(str(db_path))
    try:
        assert verify.execute("PRAGMA user_version").fetchone()[0] == 0
        assert verify.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        tables = {
            r[0]
            for r in verify.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert tables == {"pre_existing"}
    finally:
        verify.close()

    # Also verify: if a migration worker thread refuses to exit within drain/cancel
    # deadlines, dispose_analytics_engine() MUST return False (never True with live thread).
    db2 = AnalyticsDatabase(
        analytics_url=_sqlite_url(tmp_path / "stubborn-migrate.db"),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    entered = threading.Event()
    release = threading.Event()

    def _stuck_migrate(_abs_path: Path) -> None:
        entered.set()
        release.wait(timeout=10.0)

    monkeypatch.setattr(db2, "_migrate_sync", _stuck_migrate)
    t2 = asyncio.create_task(db2.init_analytics_db())
    for _ in range(100):
        if entered.is_set():
            break
        await asyncio.sleep(0.01)
    assert entered.is_set()
    try:
        assert await db2.dispose_analytics_engine(drain_timeout_s=0.05, cancel_wait_s=0.08) is False
        assert db2._prune_dead_migrate_threads() == 1
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await t2
        for _ in range(100):
            if db2._prune_dead_migrate_threads() == 0:
                break
            await asyncio.sleep(0.01)
    assert await db2.dispose_analytics_engine(drain_timeout_s=1.0) is True


@pytest.mark.parametrize(
    ("drain_s", "cancel_s"),
    [(1.0, 1.0), (0.008, 0.008)],
    ids=["normal-drain", "short-8ms-drain"],
)
async def test_delete_mode_reader_blocking_commit_aborts_on_dispose_without_committing(
    tmp_path: Path, drain_s: float, cancel_s: float
):
    """A DELETE-mode SHARED reader lets BEGIN IMMEDIATE acquire RESERVED and run
    DDL, then blocks COMMIT. Even with a very short 8 ms + 8 ms drain, using
    PRAGMA busy_timeout = 0 + cancel_event.wait() prevents any post-dispose commit
    when the reader releases immediately afterward."""
    db_path = tmp_path / f"delete-reader-commit-{drain_s}.db"
    setup = sqlite3.connect(str(db_path), isolation_level=None)
    setup.execute("PRAGMA journal_mode=DELETE")
    setup.execute("CREATE TABLE pre_existing (id INT)")
    setup.execute("INSERT INTO pre_existing VALUES (1)")
    setup.close()

    # Hold a DELETE-mode SHARED read lock so BEGIN IMMEDIATE succeeds (RESERVED)
    # while COMMIT blocks waiting to upgrade to EXCLUSIVE.
    reader = sqlite3.connect(str(db_path), isolation_level=None)
    reader.execute("BEGIN")
    assert reader.execute("SELECT id FROM pre_existing").fetchall() == [(1,)]

    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    try:
        init_task = asyncio.create_task(db.init_analytics_db())
        for _ in range(100):
            with db._migrate_state_lock:
                if db._active_migrate_conns:
                    break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.15)

        disposed = await db.dispose_analytics_engine(
            drain_timeout_s=drain_s, cancel_wait_s=cancel_s
        )
        if drain_s >= 1.0:
            assert disposed is True
    finally:
        # Release the reader immediately after dispose returns (previously inside
        # a 100 ms C busy_timeout sleep, which let COMMIT persist after shutdown!).
        reader.execute("ROLLBACK")
        reader.close()

    # Wait for init_task and worker thread to finish winding down, if still exiting.
    try:
        assert await init_task is False
    except asyncio.CancelledError:
        pass
    for _ in range(100):
        if db._prune_dead_migrate_threads() == 0:
            break
        await asyncio.sleep(0.01)
    assert db._prune_dead_migrate_threads() == 0

    verify = sqlite3.connect(str(db_path))
    try:
        assert verify.execute("PRAGMA user_version").fetchone()[0] == 0
        assert verify.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        tables = {
            r[0]
            for r in verify.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert tables == {"pre_existing"}
        assert "analytics_meta" not in tables
    finally:
        verify.close()


async def test_atomic_sqlite_cancel_aborts_commit_after_python_check(tmp_path: Path, monkeypatch):
    """Pausing AFTER _exec_cancellable_write_step's Python cancel_event check and
    BEFORE rw_conn.execute('COMMIT'), running dispose (setting cancel_event), then
    resuming MUST abort COMMIT inside SQLite via authorizer/progress hooks and roll
    back without persisting analytics_meta or user_version=1."""
    import app.core.analytics_db as adb_mod

    db_path = tmp_path / "atomic-commit-abort.db"
    setup = sqlite3.connect(str(db_path), isolation_level=None)
    setup.execute("PRAGMA journal_mode=DELETE")
    setup.execute("CREATE TABLE pre_existing (id INT)")
    setup.close()

    paused_before_commit = threading.Event()
    resume_commit = threading.Event()
    commit_exc_seen: list[tuple[str, str]] = []
    real_connect = sqlite3.connect

    class _CommitPauseProxy:
        """Thin wrapper around the real sqlite3.Connection that pauses RIGHT BEFORE
        execute('COMMIT') — after the Python cancel_event check has already passed."""

        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, *args, **kwargs):
            if sql.strip().upper() == "COMMIT":
                paused_before_commit.set()
                resume_commit.wait(timeout=10.0)
                try:
                    return self._inner.execute(sql, *args, **kwargs)
                except Exception as exc:
                    commit_exc_seen.append((type(exc).__name__, str(exc)))
                    raise
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def _wrapped_connect(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        if not kwargs.get("uri") and os.path.realpath(str(database)) == os.path.realpath(db_path):
            return _CommitPauseProxy(conn)
        return conn

    monkeypatch.setattr(adb_mod.sqlite3, "connect", _wrapped_connect)

    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    init_task = asyncio.create_task(db.init_analytics_db())
    for _ in range(200):
        if paused_before_commit.is_set():
            break
        await asyncio.sleep(0.01)
    assert paused_before_commit.is_set()

    try:
        # Shutdown returns False while the worker thread is paused right before COMMIT;
        # _cancel_migrate_event is now set.
        assert await db.dispose_analytics_engine(drain_timeout_s=0.05, cancel_wait_s=0.05) is False
    finally:
        # Resume the paused execute("COMMIT") call: SQLite itself MUST abort it!
        resume_commit.set()

    try:
        assert await init_task is False
    except asyncio.CancelledError:
        pass
    for _ in range(100):
        if db._prune_dead_migrate_threads() == 0:
            break
        await asyncio.sleep(0.01)
    assert db._prune_dead_migrate_threads() == 0
    assert await db.dispose_analytics_engine(drain_timeout_s=1.0) is True

    # Confirm the real sqlite3.Connection.execute("COMMIT") raised inside SQLite.
    assert len(commit_exc_seen) == 1
    assert commit_exc_seen[0][0] in ("DatabaseError", "OperationalError")

    verify = sqlite3.connect(str(db_path))
    try:
        assert verify.execute("PRAGMA user_version").fetchone()[0] == 0
        assert verify.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        tables = {
            r[0]
            for r in verify.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert tables == {"pre_existing"}
        assert "analytics_meta" not in tables
    finally:
        verify.close()


@pytest.mark.parametrize(
    ("drain_s", "cancel_s", "expect_first_dispose", "force_post_commit_interrupt"),
    [
        (0.008, 0.008, False, False),
        (1.0, 1.0, True, False),
        (0.008, 0.008, False, True),
    ],
    ids=["short-8ms-drain", "normal-drain", "forced-post-commit-interrupt"],
)
async def test_inflight_commit_interrupted_after_progress_sample_completes_wal_consistently(
    tmp_path: Path,
    monkeypatch,
    drain_s: float,
    cancel_s: float,
    expect_first_dispose: bool,
    force_post_commit_interrupt: bool,
):
    """Reproduce T-86 at the SQLite progress-callback boundary during a retried COMMIT:
    1. A DELETE-mode SHARED reader forces COMMIT attempt #1 to fail with SQLITE_BUSY.
    2. On COMMIT attempt #2, progress callback #2 samples cancellation as False (returning 0),
       then pauses BEFORE OP_AutoCommit executes (user_version is still 0).
    3. Disposal fires (setting cancel_event and calling conn.interrupt()), then the reader
       releases and callback #2 returns 0 -> OP_AutoCommit persists on disk (and in the
       third case SQLite raises OperationalError('interrupted') with in_transaction=False).
    Verify _commit_migration_tx does NOT treat SQLITE_INTERRUPT as proof of rollback,
    completes PRAGMA journal_mode=WAL under the same flock (never leaving user_version=1
    with journal_mode=DELETE), refuses to revive the shutting-down manager, and leaves a
    clean, runtime-connectable v1 WAL database."""
    import app.core.analytics_db as adb_mod

    db_path = tmp_path / f"t86-progress-commit-{drain_s}-{force_post_commit_interrupt}.db"
    setup = sqlite3.connect(str(db_path), isolation_level=None)
    setup.execute("PRAGMA journal_mode=DELETE")
    setup.execute("CREATE TABLE pre_existing (id INT)")
    setup.execute("INSERT INTO pre_existing VALUES (1)")
    setup.close()

    # Hold a DELETE-mode SHARED read lock so COMMIT attempt #1 fails with SQLITE_BUSY.
    reader = sqlite3.connect(str(db_path), isolation_level=None)
    reader.execute("BEGIN")
    assert reader.execute("SELECT id FROM pre_existing").fetchall() == [(1,)]

    paused_in_cb2 = threading.Event()
    resume_cb2 = threading.Event()
    attempt1_busy_seen = threading.Event()
    attempt2_outcome: list[tuple[str | None, bool]] = []
    real_connect = sqlite3.connect

    class _ProgressBoundaryProxy:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner
            self._commit_attempts = 0
            self._in_retry_commit = False
            self._retry_prog_calls = 0

        def set_progress_handler(self, handler, n: int):
            if handler is None:
                return self._inner.set_progress_handler(None, 0)

            def _wrapped_progress() -> int:
                rc = handler()  # samples cancel_event FIRST (False -> 0)
                if self._in_retry_commit:
                    self._retry_prog_calls += 1
                    if self._retry_prog_calls == 2:
                        paused_in_cb2.set()
                        resume_cb2.wait(timeout=10.0)
                    elif (
                        force_post_commit_interrupt
                        and self._retry_prog_calls == 3
                        and not self._inner.in_transaction
                    ):
                        # Force SQLITE_INTERRUPT at OP_Halt after OP_AutoCommit committed.
                        return 1
                return rc

            return self._inner.set_progress_handler(_wrapped_progress, n)

        def execute(self, sql: str, *args, **kwargs):
            if sql.strip().upper() == "COMMIT":
                self._commit_attempts += 1
                if self._commit_attempts == 1:
                    try:
                        return self._inner.execute(sql, *args, **kwargs)
                    except sqlite3.OperationalError:
                        attempt1_busy_seen.set()
                        raise
                if self._commit_attempts == 2:
                    self._in_retry_commit = True
                    self._retry_prog_calls = 0
                    try:
                        cur = self._inner.execute(sql, *args, **kwargs)
                        attempt2_outcome.append((None, self._inner.in_transaction))
                        return cur
                    except Exception as exc:
                        attempt2_outcome.append((str(exc), self._inner.in_transaction))
                        raise
                    finally:
                        self._in_retry_commit = False
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def _wrapped_connect(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        if not kwargs.get("uri") and os.path.realpath(str(database)) == os.path.realpath(db_path):
            return _ProgressBoundaryProxy(conn)
        return conn

    monkeypatch.setattr(adb_mod.sqlite3, "connect", _wrapped_connect)

    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    init_task = asyncio.create_task(db.init_analytics_db())
    for _ in range(300):
        if paused_in_cb2.is_set():
            break
        await asyncio.sleep(0.01)
    assert attempt1_busy_seen.is_set()
    assert paused_in_cb2.is_set()

    # Commit has NOT become visible yet while paused inside progress callback #2.
    assert reader.execute("PRAGMA user_version").fetchone()[0] == 0

    try:
        if expect_first_dispose:
            dispose_task = asyncio.create_task(
                db.dispose_analytics_engine(drain_timeout_s=drain_s, cancel_wait_s=cancel_s)
            )
            await asyncio.sleep(0.02)
            reader.execute("ROLLBACK")
            reader.close()
            resume_cb2.set()
            assert await dispose_task is True
        else:
            # 8 ms + 8 ms drain times out while worker is paused -> honestly returns False.
            assert (
                await db.dispose_analytics_engine(drain_timeout_s=drain_s, cancel_wait_s=cancel_s)
                is False
            )
            reader.execute("ROLLBACK")
            reader.close()
            resume_cb2.set()
    finally:
        resume_cb2.set()
        with suppress(Exception):
            reader.close()

    try:
        assert await init_task is False
    except asyncio.CancelledError:
        pass
    for _ in range(100):
        if db._prune_dead_migrate_threads() == 0:
            break
        await asyncio.sleep(0.01)
    assert db._prune_dead_migrate_threads() == 0
    if not expect_first_dispose:
        assert await db.dispose_analytics_engine(drain_timeout_s=1.0) is True

    # Confirm attempt #2 outcome: clean commit with our progress handler, or
    # OperationalError('interrupted') with in_transaction=False when forced at OP_Halt.
    expected_exc = "interrupted" if force_post_commit_interrupt else None
    assert attempt2_outcome == [(expected_exc, False)]

    # Shutdown manager MUST stay closed (never revived by the landed commit).
    assert db.is_available is False
    with pytest.raises(AnalyticsClosingError):
        async with db.analytics_session():
            pass

    # On disk: DB MUST be atomically finalized (user_version=1 AND journal_mode=wal),
    # NEVER half-migrated (user_version=1 with journal_mode=delete).
    verify = sqlite3.connect(str(db_path))
    try:
        assert verify.execute("PRAGMA user_version").fetchone()[0] == ANALYTICS_SCHEMA_VERSION
        assert verify.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert verify.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert verify.execute(
            "SELECT value FROM analytics_meta WHERE key = 'snapshot_revision'"
        ).fetchone() == (0,)
    finally:
        verify.close()

    # A fresh runtime engine connects cleanly to the finalized WAL DB (no analytics_not_initialized).
    monkeypatch.undo()
    fresh_db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    fresh_engine = fresh_db._build_engine(db_path)
    try:
        async with fresh_engine.connect() as conn:
            assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        await fresh_engine.dispose()


async def test_commit_automatic_rollback_ioerr_never_advertises_available(
    tmp_path: Path, monkeypatch
):
    """When COMMIT raises a non-interrupt DatabaseError (e.g. SQLITE_IOERR_WRITE /
    SQLITE_FULL) that triggers SQLite automatic rollback (in_transaction=False,
    user_version=0), init_analytics_db() MUST fail and NEVER advertise availability."""
    import app.core.analytics_db as adb_mod

    # 1. In-process simulation: COMMIT rolls back and raises OperationalError('disk I/O error').
    db_path = tmp_path / "ioerr-inproc.db"
    setup = sqlite3.connect(str(db_path), isolation_level=None)
    setup.execute("PRAGMA journal_mode=DELETE")
    setup.execute("CREATE TABLE pre_existing (id INT)")
    setup.close()

    real_connect = sqlite3.connect

    class _AutoRollbackCommitProxy:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, *args, **kwargs):
            if sql.strip().upper() == "COMMIT":
                # Simulate SQLite automatic rollback on IOERR: in_transaction becomes False.
                self._inner.execute("ROLLBACK")
                raise sqlite3.OperationalError("disk I/O error")
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def _wrapped_connect(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        if not kwargs.get("uri") and os.path.realpath(str(database)) == os.path.realpath(db_path):
            return _AutoRollbackCommitProxy(conn)
        return conn

    monkeypatch.setattr(adb_mod.sqlite3, "connect", _wrapped_connect)

    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await db.init_analytics_db() is False
    assert db.is_available is False
    assert db.unavailable_code == "analytics_unavailable"
    with pytest.raises(AnalyticsDbUnavailable) as exc_info:
        async with db.analytics_session():
            pass
    assert exc_info.value.status_code == 503

    monkeypatch.undo()
    verify = sqlite3.connect(str(db_path))
    try:
        assert verify.execute("PRAGMA user_version").fetchone()[0] == 0
        assert verify.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        tables = {
            r[0]
            for r in verify.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "analytics_meta" not in tables
    finally:
        verify.close()

    # 2. Real SQLite RLIMIT_FSIZE SQLITE_IOERR_WRITE automatic rollback in a child process.
    fsize_db = tmp_path / "ioerr-rlimit.db"
    child_code = """
import asyncio, os, resource, sqlite3, sys
from pathlib import Path
import app.core.analytics_db as adb_mod
from app.core.analytics_db import AnalyticsDatabase

db_path = Path(sys.argv[1])
real_connect = sqlite3.connect

class _LimitOnCommit:
    def __init__(self, inner):
        self._inner = inner
    def execute(self, sql, *args, **kwargs):
        if sql.strip().upper() == "COMMIT":
            resource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096))
        return self._inner.execute(sql, *args, **kwargs)
    def __getattr__(self, name):
        return getattr(self._inner, name)

def _wrap(database, *args, **kwargs):
    conn = real_connect(database, *args, **kwargs)
    if not kwargs.get("uri") and os.path.realpath(str(database)) == os.path.realpath(db_path):
        return _LimitOnCommit(conn)
    return conn

adb_mod.sqlite3.connect = _wrap

async def main():
    db = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        primary_url=f"sqlite+aiosqlite:///{(db_path.parent / 'p.db').as_posix()}",
        rate_limit_db_path=str(db_path.parent / "rl.db"),
    )
    ok = await db.init_analytics_db()
    assert ok is False, f"expected init failure, got {ok}"
    assert db.is_available is False
    assert db.unavailable_code == "analytics_unavailable"

asyncio.run(main())
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        child_code,
        str(fsize_db),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=20.0)
    assert proc.returncode == 0, (out.decode(), err.decode())

    check = sqlite3.connect(str(fsize_db))
    try:
        assert check.execute("PRAGMA user_version").fetchone()[0] == 0
        tables = {
            r[0]
            for r in check.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "analytics_meta" not in tables
    finally:
        check.close()


async def test_wal_finalization_isolated_from_interrupt_caps_late_shutdown_and_recovers(
    tmp_path: Path, monkeypatch
):
    """Verify:
    1. _finalize_wal_mode is isolated from dispose_analytics_engine()'s conn.interrupt().
    2. Late shutdown arriving AFTER _finalize_wal_mode starts caps the retry deadline
       to the short shutdown budget (default 2.0s) instead of keeping 30s.
    3. If a SHARED reader outlasts the bounded shutdown WAL retry (leaving
       user_version=1, DELETE on disk), runtime connections fail closed and the
       subsequent init_analytics_db() idempotently completes WAL without data loss."""
    import time

    import app.core.analytics_db as adb_mod

    assert adb_mod._WAL_FINALIZE_SHUTDOWN_TIMEOUT_S == 2.0

    # --- Part A: WAL finalization immune to dispose's conn.interrupt() ---
    db_a_path = tmp_path / "wal-no-interrupt.db"
    setup_a = sqlite3.connect(str(db_a_path), isolation_level=None)
    setup_a.execute("PRAGMA journal_mode=DELETE")
    setup_a.execute("CREATE TABLE pre (id INT)")
    setup_a.close()

    paused_in_wal = threading.Event()
    resume_wal = threading.Event()
    interrupt_called_during_wal: list[bool] = []
    real_connect = sqlite3.connect

    class _WalPauseProxy:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner
            self._in_wal = False

        def execute(self, sql: str, *args, **kwargs):
            if sql.strip().upper() == "PRAGMA JOURNAL_MODE=WAL":
                self._in_wal = True
                paused_in_wal.set()
                resume_wal.wait(timeout=10.0)
                try:
                    return self._inner.execute(sql, *args, **kwargs)
                finally:
                    self._in_wal = False
            return self._inner.execute(sql, *args, **kwargs)

        def interrupt(self):
            if self._in_wal:
                interrupt_called_during_wal.append(True)
            return self._inner.interrupt()

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def _wrap_a(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        if not kwargs.get("uri") and os.path.realpath(str(database)) == os.path.realpath(db_a_path):
            return _WalPauseProxy(conn)
        return conn

    monkeypatch.setattr(adb_mod.sqlite3, "connect", _wrap_a)

    db_a = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_a_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    init_a = asyncio.create_task(db_a.init_analytics_db())
    for _ in range(200):
        if paused_in_wal.is_set():
            break
        await asyncio.sleep(0.01)
    assert paused_in_wal.is_set()

    dispose_a = asyncio.create_task(
        db_a.dispose_analytics_engine(drain_timeout_s=1.0, cancel_wait_s=1.0)
    )
    await asyncio.sleep(0.03)
    resume_wal.set()
    assert await dispose_a is True
    assert await init_a is False
    # rw_conn was unregistered from _active_migrate_conns before WAL finalization!
    assert interrupt_called_during_wal == []

    check_a = sqlite3.connect(str(db_a_path))
    try:
        assert check_a.execute("PRAGMA user_version").fetchone()[0] == ANALYTICS_SCHEMA_VERSION
        assert check_a.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert check_a.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        check_a.close()

    # --- Part B & C: Late shutdown caps WAL retry budget + durable recovery ---
    monkeypatch.undo()
    monkeypatch.setattr(adb_mod, "_WAL_FINALIZE_SHUTDOWN_TIMEOUT_S", 0.15)

    db_b_path = tmp_path / "wal-late-shutdown.db"
    setup_b = sqlite3.connect(str(db_b_path), isolation_level=None)
    setup_b.execute("PRAGMA journal_mode=DELETE")
    setup_b.execute("CREATE TABLE pre (id INT)")
    setup_b.execute("INSERT INTO pre VALUES (7)")
    setup_b.close()

    wal_retry_started = threading.Event()
    post_commit_reader: list[sqlite3.Connection] = []

    class _PostCommitReaderProxy:
        """Opens a real DELETE-mode SHARED reader right after COMMIT succeeds so
        PRAGMA journal_mode=WAL begins BEFORE shutdown (normal 30s budget) and
        loops on SQLITE_BUSY until late shutdown arrives."""

        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, *args, **kwargs):
            upper = sql.strip().upper()
            if upper == "PRAGMA JOURNAL_MODE=WAL":
                wal_retry_started.set()
                return self._inner.execute(sql, *args, **kwargs)
            cur = self._inner.execute(sql, *args, **kwargs)
            if upper == "COMMIT" and not post_commit_reader:
                r = real_connect(
                    str(db_b_path), isolation_level=None, check_same_thread=False
                )
                r.execute("BEGIN")
                r.execute("SELECT id FROM pre").fetchall()
                post_commit_reader.append(r)
            return cur

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def _wrap_b(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        if not kwargs.get("uri") and os.path.realpath(str(database)) == os.path.realpath(db_b_path):
            return _PostCommitReaderProxy(conn)
        return conn

    monkeypatch.setattr(adb_mod.sqlite3, "connect", _wrap_b)

    db_b = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_b_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    init_b = asyncio.create_task(db_b.init_analytics_db())
    try:
        for _ in range(200):
            if wal_retry_started.is_set():
                break
            await asyncio.sleep(0.01)
        assert wal_retry_started.is_set()
        assert len(post_commit_reader) == 1

        # Trigger LATE shutdown AFTER _finalize_wal_mode already started retrying.
        t0 = time.monotonic()
        disposed_b = await db_b.dispose_analytics_engine(drain_timeout_s=2.0, cancel_wait_s=1.0)
        elapsed = time.monotonic() - t0
        assert disposed_b is True
        # Late shutdown capped the retry deadline to 0.15s instead of the 30s startup budget!
        assert elapsed < 1.0, f"late shutdown WAL retry took too long: {elapsed:.2f}s"
        assert await init_b is False
    finally:
        for r in post_commit_reader:
            with suppress(Exception):
                r.execute("ROLLBACK")
            with suppress(Exception):
                r.close()

    monkeypatch.undo()

    # On disk after SHARED reader outlasted shutdown WAL retry: intact (uv=1, DELETE).
    check_b = sqlite3.connect(str(db_b_path))
    try:
        assert check_b.execute("PRAGMA user_version").fetchone()[0] == ANALYTICS_SCHEMA_VERSION
        assert check_b.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        assert check_b.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        check_b.close()

    # Runtime connections MUST still fail closed while journal_mode != wal.
    rt_db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_b_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    rt_engine = rt_db._build_engine(db_b_path)
    try:
        with pytest.raises(AnalyticsNotInitializedError):
            async with rt_engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
    finally:
        await rt_engine.dispose()

    # Subsequent init_analytics_db() cleanly detects (uv==expected, DELETE) under
    # migrate lock and completes PRAGMA journal_mode=WAL with zero corruption.
    recovered_db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_b_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await recovered_db.init_analytics_db() is True
    try:
        async with recovered_db.analytics_session() as s:
            assert (await s.execute(text("PRAGMA journal_mode"))).scalar_one().lower() == "wal"
            assert (await s.execute(text("PRAGMA user_version"))).scalar_one() == ANALYTICS_SCHEMA_VERSION
            assert (await s.execute(text("PRAGMA integrity_check"))).scalar_one() == "ok"
            rev = (
                await s.execute(
                    text("SELECT value FROM analytics_meta WHERE key = 'snapshot_revision'")
                )
            ).scalar_one()
            assert rev == 0
    finally:
        await recovered_db.dispose_analytics_engine()


@pytest.mark.parametrize("interrupt_at", ["execute", "cursor_fetch"])
async def test_post_commit_verification_isolated_from_dispose_interrupt_and_retries_stale_interrupt(
    tmp_path: Path, monkeypatch, interrupt_at: str
):
    """Reproduce T-90 & T-92: COMMIT lands on disk and raises SQLITE_INTERRUPT with
    in_transaction=False; pause inside _verify_migration_committed's sqlite_master
    query and call dispose_analytics_engine(). Covers BOTH:
    - interrupt_at='execute': stale SQLITE_INTERRUPT raised by execute().
    - interrupt_at='cursor_fetch': execute() succeeds, cursor advances past the
      first SQLite step, and a REAL native conn.interrupt() fires before fetchall().
    Verify rw_conn is unregistered before verification (0 dispose interrupts),
    the interrupted cursor is cleanly closed, execute+fetch retries, and WAL
    finalization completes cleanly (user_version=1, journal_mode=wal)."""
    import app.core.analytics_db as adb_mod

    db_path = tmp_path / f"t90-verify-interrupt-{interrupt_at}.db"
    setup = sqlite3.connect(str(db_path), isolation_level=None)
    setup.execute("PRAGMA journal_mode=DELETE")
    setup.execute("CREATE TABLE pre_existing (id INT)")
    setup.close()

    paused_in_verify = threading.Event()
    resume_verify = threading.Event()
    interrupt_called_during_verify: list[bool] = []
    sqlite_master_calls = [0]
    interrupted_cursors_closed = [0]
    real_fetch_interrupt_seen: list[str] = []
    real_connect = sqlite3.connect

    class _InterruptOnFetchCursor:
        def __init__(self, inner_cur: sqlite3.Cursor, inner_conn: sqlite3.Connection) -> None:
            self._cur = inner_cur
            self._conn = inner_conn

        def fetchall(self):
            # Advance past the first SQLite step so the cursor is genuinely active.
            first = self._cur.fetchone()
            assert first is not None
            # Deliver a REAL native conn.interrupt() (simulating a pre-unregister
            # snapshot interrupt arriving while the verification cursor is active).
            self._conn.interrupt()
            try:
                return [first, *self._cur.fetchall()]
            except sqlite3.OperationalError as exc:
                real_fetch_interrupt_seen.append(str(exc))
                raise

        def close(self):
            interrupted_cursors_closed[0] += 1
            return self._cur.close()

        def __getattr__(self, name: str):
            return getattr(self._cur, name)

    class _VerifyBoundaryProxy:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner
            self._in_commit = False
            self._prog_calls = 0
            self._in_verify = False

        def set_progress_handler(self, handler, n: int):
            if handler is None:
                return self._inner.set_progress_handler(None, 0)

            def _wrapped_progress() -> int:
                rc = handler()
                if self._in_commit:
                    self._prog_calls += 1
                    # Force SQLITE_INTERRUPT at OP_Halt after OP_AutoCommit committed.
                    if self._prog_calls == 3 and not self._inner.in_transaction:
                        return 1
                return rc

            return self._inner.set_progress_handler(_wrapped_progress, n)

        def execute(self, sql: str, *args, **kwargs):
            upper = sql.strip().upper()
            if upper == "COMMIT":
                self._in_commit = True
                self._prog_calls = 0
                try:
                    return self._inner.execute(sql, *args, **kwargs)
                finally:
                    self._in_commit = False
            if "FROM SQLITE_MASTER" in upper:
                sqlite_master_calls[0] += 1
                if sqlite_master_calls[0] == 1:
                    self._in_verify = True
                    try:
                        paused_in_verify.set()
                        resume_verify.wait(timeout=10.0)
                        if interrupt_at == "execute":
                            raise sqlite3.OperationalError("interrupted")
                        # execute() succeeds; deliver real conn.interrupt() during cursor fetch.
                        real_cur = self._inner.execute(sql, *args, **kwargs)
                        return _InterruptOnFetchCursor(real_cur, self._inner)
                    finally:
                        self._in_verify = False
            return self._inner.execute(sql, *args, **kwargs)

        def interrupt(self):
            if self._in_verify:
                interrupt_called_during_verify.append(True)
            return self._inner.interrupt()

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def _wrapped_connect(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        if not kwargs.get("uri") and os.path.realpath(str(database)) == os.path.realpath(db_path):
            return _VerifyBoundaryProxy(conn)
        return conn

    monkeypatch.setattr(adb_mod.sqlite3, "connect", _wrapped_connect)

    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    init_task = asyncio.create_task(db.init_analytics_db())
    for _ in range(200):
        if paused_in_verify.is_set():
            break
        await asyncio.sleep(0.01)
    assert paused_in_verify.is_set()

    # Trigger dispose (with short drain_timeout_s=0.05 so BOTH initial and post-drain
    # _interrupt_active_migrations() fire while paused inside sqlite_master!).
    dispose_task = asyncio.create_task(
        db.dispose_analytics_engine(drain_timeout_s=0.05, cancel_wait_s=1.0)
    )
    await asyncio.sleep(0.08)
    resume_verify.set()

    assert await dispose_task is True
    try:
        assert await init_task is False
    except asyncio.CancelledError:
        pass

    # rw_conn was unregistered BEFORE _verify_migration_committed ran (0 interrupts),
    # and the stale SQLITE_INTERRUPT (at execute or cursor fetch) was retried cleanly!
    assert interrupt_called_during_verify == []
    assert sqlite_master_calls[0] == 2
    if interrupt_at == "cursor_fetch":
        assert real_fetch_interrupt_seen == ["interrupted"]
        assert interrupted_cursors_closed[0] == 1
    assert db.is_available is False

    # DB MUST end cleanly in (user_version=1, journal_mode=wal, integrity_check=ok).
    verify = sqlite3.connect(str(db_path))
    try:
        assert verify.execute("PRAGMA user_version").fetchone()[0] == ANALYTICS_SCHEMA_VERSION
        assert verify.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert verify.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert verify.execute(
            "SELECT value FROM analytics_meta WHERE key = 'snapshot_revision'"
        ).fetchone() == (0,)
    finally:
        verify.close()

    monkeypatch.undo()
    fresh_db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    fresh_engine = fresh_db._build_engine(db_path)
    try:
        async with fresh_engine.connect() as conn:
            assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        await fresh_engine.dispose()


async def test_aborted_close_never_closes_pooled_connection_reused_by_another_session(
    tmp_path: Path,
):
    """In a 1-slot pool, if Session A commits (returning its connection to the
    pool) and Session B checks out that pooled connection for a write transaction,
    cancelling Session A's close() MUST NOT close Session B's active connection."""
    db_path = tmp_path / "one-slot-pool.db"
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await db.init_analytics_db() is True
    try:
        a_committed_and_in_close = asyncio.Event()
        b_holding_write_lock = asyncio.Event()
        a_cancelled_and_cleaned = asyncio.Event()

        async def _session_a():
            async with db.analytics_session() as s_a:
                await s_a.execute(
                    text("INSERT INTO analytics_meta (key, value) VALUES ('from_a', 1)")
                )
                await s_a.commit()  # returns the single pooled connection to the pool

                async def _paused_close():
                    a_committed_and_in_close.set()
                    await asyncio.sleep(60)

                s_a.close = _paused_close  # type: ignore[method-assign]

        async def _session_b():
            await a_committed_and_in_close.wait()
            async with db.analytics_session() as s_b:
                await s_b.execute(text("BEGIN IMMEDIATE"))
                await s_b.execute(
                    text("INSERT INTO analytics_meta (key, value) VALUES ('from_b', 42)")
                )
                b_holding_write_lock.set()
                await a_cancelled_and_cleaned.wait()
                await s_b.commit()

        task_a = asyncio.create_task(_session_a())
        task_b = asyncio.create_task(_session_b())
        await b_holding_write_lock.wait()

        # Cancel Session A while Session B owns the single pooled connection.
        task_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_a
        # Wait for Session A's cleanup task to finish (leaving only Session B active).
        for _ in range(100):
            if db.active_session_count == 1:
                break
            await asyncio.sleep(0.01)
        assert db.active_session_count == 1

        # Session B MUST commit cleanly on its connection without OperationalError!
        a_cancelled_and_cleaned.set()
        await task_b

        async with db.analytics_session() as check_s:
            rows = dict(
                (await check_s.execute(text("SELECT key, value FROM analytics_meta"))).fetchall()
            )
            assert rows["from_a"] == 1
            assert rows["from_b"] == 42
    finally:
        assert await db.dispose_analytics_engine(drain_timeout_s=1.0) is True


async def test_drain_cancel_inside_real_close_rollback_event_releases_writer_lock(
    tmp_path: Path,
):
    """When CancelledError hits inside SQLAlchemy's engine 'rollback' event during
    real session.close() (AFTER Session._close_impl already detached _transaction),
    _cleanup_aborted_session must invalidate/close the tracked Connection so the
    SQLite writer lock is genuinely released before dispose_analytics_engine returns True."""
    from sqlalchemy import event
    from sqlalchemy.util import await_only

    db_path = tmp_path / "cancel-rollback-event.db"
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await db.init_analytics_db() is True
    assert db.engine is not None

    in_rollback = asyncio.Event()
    armed = [False]
    detached_inside_rb: list[bool] = []
    session_ref: list[object] = []

    @event.listens_for(db.engine.sync_engine, "rollback")
    def _pause_in_rollback(_conn):
        if armed[0]:
            armed[0] = False
            # Confirm ORM Session._close_impl already detached _transaction!
            detached_inside_rb.append(session_ref[0].sync_session.get_transaction() is None)
            in_rollback.set()
            await_only(asyncio.sleep(60))

    async def _holder():
        async with db.analytics_session() as session:
            session_ref.append(session)
            await session.execute(text("BEGIN IMMEDIATE"))
            await session.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('rb_lock_test', 99)")
            )
            armed[0] = True
            # Exiting the context enters real AsyncSession.close() -> detaches
            # _transaction -> triggers engine 'rollback' event -> pauses there.

    holder_task = asyncio.create_task(_holder())
    await in_rollback.wait()
    assert detached_inside_rb == [True]
    assert db.active_session_count == 1

    disposed = await db.dispose_analytics_engine(drain_timeout_s=0.05, cancel_wait_s=1.0)
    assert disposed is True
    assert db.active_session_count == 0
    with pytest.raises(asyncio.CancelledError):
        await holder_task

    # Prove the SQLite writer lock was genuinely released and the write rolled back.
    probe = sqlite3.connect(str(db_path), timeout=0.0, isolation_level=None)
    try:
        probe.execute("PRAGMA busy_timeout = 0")
        probe.execute("BEGIN IMMEDIATE")
        row = probe.execute(
            "SELECT value FROM analytics_meta WHERE key = 'rb_lock_test'"
        ).fetchone()
        assert row is None
        probe.execute("ROLLBACK")
    finally:
        probe.close()


async def test_drain_does_not_return_true_while_worker_thread_is_alive(
    tmp_path: Path, monkeypatch
):
    """Pausing the migration worker thread after _migrate_sync returns (during its
    post-work completion callback/exit) must keep dispose_analytics_engine() from
    returning True while Thread.is_alive() is still True."""
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(tmp_path / "post-work-thread-alive.db"),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    in_post_work = threading.Event()
    release_post_work = threading.Event()
    loop = asyncio.get_running_loop()
    orig_call_soon = loop.call_soon_threadsafe

    def _paused_call_soon(callback, *args, **kwargs):
        if threading.current_thread().name == "analytics-db-migrate":
            in_post_work.set()
            release_post_work.wait(timeout=10.0)
        return orig_call_soon(callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_soon_threadsafe", _paused_call_soon)

    init_task = asyncio.create_task(db.init_analytics_db())
    for _ in range(200):
        if in_post_work.is_set():
            break
        await asyncio.sleep(0.01)
    assert in_post_work.is_set()

    with db._migrate_state_lock:
        worker_threads = list(db._active_migrate_threads)
    assert len(worker_threads) == 1 and worker_threads[0].is_alive()

    try:
        # Drain/cancel deadlines expire while worker thread is still alive -> MUST return False!
        assert await db.dispose_analytics_engine(drain_timeout_s=0.05, cancel_wait_s=0.08) is False
        assert worker_threads[0].is_alive()
    finally:
        release_post_work.set()
        with pytest.raises(asyncio.CancelledError):
            await init_task
        worker_threads[0].join(timeout=5.0)

    assert not worker_threads[0].is_alive()
    assert await db.dispose_analytics_engine(drain_timeout_s=1.0) is True


async def test_preflight_to_open_race_does_not_checkpoint_newer_wal(tmp_path: Path, monkeypatch):
    """On a preflight-to-open upgrade race, NO_CKPT_ON_CLOSE preserves main .db
    and -wal bytes without checkpointing or removing the newer WAL. (Static
    rejection in _inspect_sqlite_files_readonly prevents -shm creation altogether;
    a racing writable open itself may touch/recreate a missing -shm index.)"""
    import app.core.analytics_db as adb_mod

    # Prepare a crash-left newer-version WAL DB (uv=3, uncheckpointed >16 KiB -wal).
    newer_src = tmp_path / "newer-src.db"
    c1 = sqlite3.connect(str(newer_src))
    c1.execute("PRAGMA journal_mode=WAL")
    c1.execute("CREATE TABLE sentinel (payload TEXT)")
    c1.execute(f"PRAGMA user_version = {ANALYTICS_SCHEMA_VERSION}")
    c1.commit()
    c2 = sqlite3.connect(str(newer_src))
    c2.execute("SELECT * FROM sentinel").fetchall()
    c1.execute("PRAGMA wal_autocheckpoint = 0")
    c1.execute("INSERT INTO sentinel VALUES (?)", ("w" * 16_000,))
    c1.execute(f"PRAGMA user_version = {ANALYTICS_SCHEMA_VERSION + 2}")
    c1.commit()
    newer_bytes = {
        suf: Path(f"{newer_src}{suf}").read_bytes()
        for suf in ("", "-wal", "-shm")
        if Path(f"{newer_src}{suf}").exists()
    }
    c2.close()
    c1.close()
    assert len(newer_bytes["-wal"]) > 16_000

    # 1. Runtime engine race: preflight reports v1 WAL, then files are replaced before open.
    rt_target = tmp_path / "race-runtime.db"
    for suf, data in newer_bytes.items():
        Path(f"{rt_target}{suf}").write_bytes(data)

    monkeypatch.setattr(
        adb_mod,
        "_inspect_sqlite_files_readonly",
        lambda _p: adb_mod._SqliteFileInfo(
            exists=True,
            is_sqlite=True,
            user_version=ANALYTICS_SCHEMA_VERSION,
            is_wal=True,
            wal_unrecognized=False,
        ),
    )

    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(rt_target),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    engine = db._build_engine(rt_target)
    try:
        with pytest.raises(AnalyticsIncompatibleError):
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
    finally:
        await engine.dispose()

    assert rt_target.read_bytes() == newer_bytes[""]
    assert Path(f"{rt_target}-wal").read_bytes() == newer_bytes["-wal"]

    # 2. Migration race: preflight reports v1 WAL, then _migrate_sync opens R/W against uv=3 WAL.
    mig_target = tmp_path / "race-migrate.db"
    for suf, data in newer_bytes.items():
        Path(f"{mig_target}{suf}").write_bytes(data)

    mig_db = AnalyticsDatabase(
        analytics_url=_sqlite_url(mig_target),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await mig_db.init_analytics_db() is False
    assert mig_db.unavailable_code == "analytics_incompatible"
    assert mig_target.read_bytes() == newer_bytes[""]
    assert Path(f"{mig_target}-wal").read_bytes() == newer_bytes["-wal"]


async def test_inaccessible_ancestor_permission_error_degrades_instead_of_crashing(tmp_path: Path):
    restricted = tmp_path / "no_exec_ancestor"
    restricted.mkdir()
    now = [0.0]
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(restricted / "sub" / "analytics.db"),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        retry_cooldown_s=30.0,
        clock=lambda: now[0],
    )
    restricted.chmod(0o000)
    try:
        # Must degrade cleanly (return False), NOT crash startup with PermissionError.
        assert await db.init_analytics_db() is False
        assert db.unavailable_code == "analytics_unavailable"
        with pytest.raises(AnalyticsDbUnavailable) as exc_info:
            async with db.analytics_session():
                pass
        assert exc_info.value.status_code == 503

        # Once permissions return and cooldown elapses, automatic recovery succeeds.
        restricted.chmod(0o755)
        now[0] = 30.0
        async with db.analytics_session() as s:
            assert (await s.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        restricted.chmod(0o755)
        await db.dispose_analytics_engine()


async def test_startup_log_default_path_runtime_connect_readonly_and_live_upgrade_rejection(
    tmp_path: Path, monkeypatch
):
    """Task 6.4 audit: verify default analytics DB path, startup log containing
    resolved absolute path + sqlite3.sqlite_version, runtime connect hook never
    issuing DDL or journal_mode writes, and a running manager rejecting a live
    external user_version upgrade without modifying file bytes."""
    import app.core.analytics_db as adb_mod

    # 1. Default Settings path (when ANALYTICS_DATABASE_URL is unset) is data/analytics.db.
    assert Settings.model_fields["analytics_database_url"].default == (
        "sqlite+aiosqlite:///./data/analytics.db"
    )
    monkeypatch.delenv("ANALYTICS_DATABASE_URL", raising=False)
    assert Settings(_env_file=None).analytics_database_url.endswith("data/analytics.db")

    # 2. Startup init_analytics_db() logs absolute path & sqlite3.sqlite_version.
    info_logs: list[tuple[str, dict]] = []
    orig_info = adb_mod.logger.info

    def _capture_info(event_name, **kw):
        info_logs.append((event_name, kw))
        return orig_info(event_name, **kw)

    monkeypatch.setattr(adb_mod.logger, "info", _capture_info)

    db_path = tmp_path / "audit-analytics.db"
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await db.init_analytics_db() is True
    try:
        init_entries = [kw for ev, kw in info_logs if ev == "analytics_db.init"]
        assert init_entries
        assert init_entries[-1]["path"] == os.path.realpath(db_path)
        assert Path(init_entries[-1]["path"]).is_absolute()
        assert init_entries[-1]["sqlite_version"] == sqlite3.sqlite_version

        # 3. Runtime connect hook MUST NOT execute DDL or PRAGMA journal_mode=<val>.
        #    Verify on a brand-new engine connection via SQLite authorizer.
        pragma_calls: list[tuple[str | None, str | None]] = []
        ddl_actions: list[int] = []
        probe_eng = db._build_engine(db_path)
        try:
            from sqlalchemy import event as sa_event

            @sa_event.listens_for(probe_eng.sync_engine, "connect", insert=True)
            def _install_authorizer(dbapi_conn, _rec):
                raw_aio = getattr(dbapi_conn, "_connection", None)
                raw_sql = getattr(raw_aio, "_conn", None) if raw_aio is not None else dbapi_conn

                def _auth(action, arg1, arg2, _db, _src):
                    if action == sqlite3.SQLITE_PRAGMA:
                        pragma_calls.append((arg1, arg2))
                    elif action in (
                        sqlite3.SQLITE_CREATE_TABLE,
                        sqlite3.SQLITE_CREATE_INDEX,
                        sqlite3.SQLITE_ALTER_TABLE,
                        sqlite3.SQLITE_DROP_TABLE,
                        sqlite3.SQLITE_DROP_INDEX,
                    ):
                        ddl_actions.append(action)
                    return sqlite3.SQLITE_OK

                if raw_aio is not None and raw_sql is not None:
                    dbapi_conn.await_(raw_aio._execute(raw_sql.set_authorizer, _auth))
                else:
                    raw_sql.set_authorizer(_auth)

            async with probe_eng.connect() as conn:
                assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1
        finally:
            await probe_eng.dispose()

        assert ddl_actions == []
        # journal_mode may ONLY be queried (arg2 is None), never written (arg2 non-None).
        jm_writes = [
            (p, v) for p, v in pragma_calls if (p or "").lower() == "journal_mode" and v is not None
        ]
        assert jm_writes == []
        assert any((p or "").lower() == "journal_mode" and v is None for p, v in pragma_calls)
        assert any((p or "").lower() == "user_version" and v is None for p, v in pragma_calls)

        # 4. External user_version upgrade on disk: fresh runtime connection on a
        #    running AnalyticsDatabase rejects with AnalyticsIncompatibleError (503)
        #    and leaves file bytes untouched!
        assert db.engine is not None
        await db.engine.dispose()  # force next checkout to open a fresh runtime connection
        ext = sqlite3.connect(str(db_path))
        try:
            ext.execute(f"PRAGMA user_version = {ANALYTICS_SCHEMA_VERSION + 1}")
            ext.commit()
        finally:
            ext.close()
        before_bytes = {
            suf: (Path(f"{db_path}{suf}").read_bytes() if Path(f"{db_path}{suf}").exists() else None)
            for suf in ("", "-wal", "-shm")
        }
        with pytest.raises(AnalyticsIncompatibleError) as inc_exc:
            async with db.analytics_session() as s:
                await s.execute(text("SELECT 1"))
        assert inc_exc.value.status_code == 503
        assert db.is_available is False
        assert db.unavailable_code == "analytics_incompatible"
        after_bytes = {
            suf: (Path(f"{db_path}{suf}").read_bytes() if Path(f"{db_path}{suf}").exists() else None)
            for suf in ("", "-wal", "-shm")
        }
        assert after_bytes == before_bytes
    finally:
        await db.dispose_analytics_engine()


async def test_cold_wal_preflight_off_event_loop_cancellable_and_bytes_untouched(
    tmp_path: Path, monkeypatch
):
    """T-185 HIGH & T-188 H1/L3: cold-checkout WAL preflight uses GIL-releasing
    batched NumPy checksums + single-flight coalescing on daemon threads, stays
    responsive under concurrent cold checkouts, aborts promptly on slow WAL
    deadline with ``query_budget_exceeded``, leaks zero pool slots, and never
    modifies ``.db`` / ``-wal`` bytes."""
    import time

    import app.core.analytics_db as adb_mod

    db_path = tmp_path / "big-wal-preflight.db"
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=6,
        max_overflow=0,
    )
    assert await db.init_analytics_db() is True
    try:
        assert db.engine is not None
        await db.engine.dispose()  # cold pool

        c_read = sqlite3.connect(str(db_path))
        c_write = sqlite3.connect(str(db_path))
        try:
            c_read.execute("BEGIN")
            c_read.execute("SELECT key FROM analytics_meta LIMIT 1").fetchall()
            c_write.execute("PRAGMA wal_autocheckpoint = 0")
            c_write.execute("BEGIN")
            c_write.execute("CREATE TABLE _pad (id INTEGER PRIMARY KEY, body TEXT)")
            blob = "p" * 3500
            c_write.executemany("INSERT INTO _pad (body) VALUES (?)", [(blob,) for _ in range(6000)])
            c_write.commit()
            c_write.close()

            wal_path = Path(f"{db_path}-wal")
            assert wal_path.exists() and wal_path.stat().st_size > 15 * 1024 * 1024
            before_db = db_path.read_bytes()
            before_wal = wal_path.read_bytes()

            # 1) 6 concurrent cold checkouts on a real >15 MiB WAL: single-flight +
            #    GIL-releasing NumPy checksum complete cleanly with tiny event-loop gap!
            stop_hb1 = asyncio.Event()
            max_gap1 = [0.0]

            async def _hb(stop_ev: asyncio.Event, out: list[float]) -> None:
                last = time.monotonic()
                while not stop_ev.is_set():
                    await asyncio.sleep(0.01)
                    now = time.monotonic()
                    out[0] = max(out[0], now - last)
                    last = now

            async def _cold_read() -> int:
                async with db.analytics_session(deadline=time.monotonic() + 3.0) as s:
                    return int((await s.execute(text("SELECT 1"))).scalar_one())

            hb1 = asyncio.create_task(_hb(stop_hb1, max_gap1))
            try:
                vals = await asyncio.gather(*[_cold_read() for _ in range(6)])
            finally:
                stop_hb1.set()
                await hb1
            assert vals == [1] * 6
            assert max_gap1[0] < 0.08, f"event loop stalled under 6 concurrent cold WAL checkouts: {max_gap1[0]:.3f}s"

            # Verify preflight worker threads are all daemon=True (L3).
            preflight_threads = [
                t for t in threading.enumerate() if t.name.startswith("analytics-preflight-")
            ]
            assert preflight_threads and all(t.daemon for t in preflight_threads)

            # 2) Slow/huge WAL preflight exceeding caller deadline -> aborts promptly
            #    at deadline with 503 query_budget_exceeded, zero loop stall, zero
            #    pool leak, and .db / -wal bytes untouched!
            await db.engine.dispose()
            before_db = db_path.read_bytes()
            before_wal = wal_path.read_bytes()

            orig_read_batch = adb_mod._read_wal_batch
            batch_reads = [0]

            def _slow_read_batch(wf, max_bytes: int) -> bytes:
                batch_reads[0] += 1
                time.sleep(0.03)
                return orig_read_batch(wf, max_bytes)

            monkeypatch.setattr(adb_mod, "_read_wal_batch", _slow_read_batch)

            stop_hb2 = asyncio.Event()
            max_gap2 = [0.0]
            hb2 = asyncio.create_task(_hb(stop_hb2, max_gap2))
            try:
                t0 = time.monotonic()
                with pytest.raises(AnalyticsDbUnavailable) as exc_info:
                    async with db.analytics_session(deadline=t0 + 0.12):
                        pass
                elapsed = time.monotonic() - t0
            finally:
                stop_hb2.set()
                await hb2

            assert exc_info.value.status_code == 503
            assert exc_info.value.code == "query_budget_exceeded"
            assert elapsed < 0.25, f"cold WAL preflight overran 0.12s deadline: {elapsed:.3f}s"
            assert max_gap2[0] < 0.06, f"event loop stalled during slow WAL preflight: {max_gap2[0]:.3f}s"
            assert db.engine.sync_engine.pool.checkedout() == 0
            # Worker stopped promptly via stop_event (did not read all ~95 batches!).
            reads_at_cancel = batch_reads[0]
            await asyncio.sleep(0.08)
            assert batch_reads[0] <= reads_at_cancel + 1
            assert db.is_available is True
            assert db_path.read_bytes() == before_db
            assert wal_path.read_bytes() == before_wal
        finally:
            c_write.close()
            c_read.close()
    finally:
        await db.dispose_analytics_engine()


async def test_on_connect_cancellation_under_exclusive_wal_lock_drains_aiosqlite_worker(
    tmp_path: Path,
):
    """T-187 HIGH #2: cancelling _on_connect's PRAGMA user_version while blocked
    on a native exclusive WAL lock must interrupt & drain the newly opened
    aiosqlite worker so dispose_analytics_engine() leaves zero live workers."""
    import time

    db_path = tmp_path / "excl-lock-connect.db"
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await db.init_analytics_db() is True
    try:
        assert db.engine is not None
        await db.engine.dispose()  # cold pool -> next checkout opens fresh aiosqlite worker

        before_threads = set(threading.enumerate())
        excl = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            excl.execute("PRAGMA locking_mode = EXCLUSIVE")
            excl.execute("BEGIN EXCLUSIVE")
            excl.execute("INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('excl', 1)")

            t0 = time.monotonic()
            with pytest.raises(AnalyticsDbUnavailable) as exc_info:
                async with db.analytics_session(deadline=t0 + 0.15):
                    pass
            elapsed = time.monotonic() - t0
            assert exc_info.value.status_code == 503
            assert exc_info.value.code == "query_budget_exceeded"
            assert elapsed < 0.45, f"_on_connect cancel overran 0.15s deadline: {elapsed:.3f}s"
            assert db.engine.sync_engine.pool.checkedout() == 0
        finally:
            excl.execute("ROLLBACK")
            excl.execute("PRAGMA locking_mode = NORMAL")
            excl.execute("SELECT 1").fetchall()
            excl.close()

        assert await db.dispose_analytics_engine(drain_timeout_s=3.0) is True
        # Every aiosqlite worker thread spawned during the cancelled _on_connect MUST have exited
        # (without requiring gc.collect()).
        leftover = [
            t
            for t in (set(threading.enumerate()) - before_threads)
            if t.is_alive() and not t.name.startswith("analytics-preflight-")
        ]
        assert leftover == [], f"live worker threads leaked after dispose: {leftover}"
    finally:
        await db.dispose_analytics_engine()


async def test_ensure_available_shielded_recovery_survives_caller_timeout(
    tmp_path: Path, monkeypatch
):
    """T-188 M1: a caller timing out while awaiting ensure_available() must NOT
    cancel the shared recovery task or leave _init_in_progress reset while
    migration runs; recovery completes in the background and the next caller
    immediately succeeds without another 30s cooldown."""
    import time

    locked_dir = tmp_path / "shielded-rec"
    locked_dir.mkdir()
    locked_dir.chmod(0o555)
    now = [0.0]

    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(locked_dir / "analytics.db"),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        retry_cooldown_s=30.0,
        clock=lambda: now[0],
    )
    try:
        assert await db.init_analytics_db() is False
        locked_dir.chmod(0o755)
        now[0] = 30.0

        entered = threading.Event()
        release = threading.Event()
        orig_migrate = db._migrate_sync

        def _slow_migrate(abs_path: Path) -> None:
            entered.set()
            release.wait(timeout=5.0)
            orig_migrate(abs_path)

        monkeypatch.setattr(db, "_migrate_sync", _slow_migrate)

        # Caller 1 triggers recovery with a short deadline (0.08s) and times out -> 503.
        t0 = time.monotonic()
        with pytest.raises(AnalyticsDbUnavailable) as exc1:
            async with db.analytics_session(deadline=t0 + 0.08, clock=time.monotonic):
                pass
        assert exc1.value.status_code == 503
        assert exc1.value.code == "query_budget_exceeded"
        assert entered.is_set()

        # Recovery is STILL in progress (not aborted!), and Caller 2 gets immediate 503.
        assert db._init_in_progress is True
        with pytest.raises(AnalyticsDbUnavailable) as exc2:
            async with asyncio.timeout(0.2):
                async with db.analytics_session():
                    pass
        assert exc2.value.status_code == 503

        # Release migration: shared recovery finishes cleanly in background!
        release.set()
        for _ in range(200):
            if db.is_available:
                break
            await asyncio.sleep(0.01)
        assert db.is_available is True
        assert db._init_in_progress is False

        # Caller 3 succeeds IMMEDIATELY at the SAME clock time (no 30s cooldown penalty!).
        async with db.analytics_session() as s:
            assert (await s.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        locked_dir.chmod(0o755)
        await db.dispose_analytics_engine()


def test_batched_numpy_wal_preflight_detects_late_newer_user_version(tmp_path: Path):
    """Verify batched NumPy WAL preflight matches SQLite §4.1 bit-for-bit across
    hundreds of committed frames and rejects a late page-1 user_version bump."""
    import app.core.analytics_db as adb_mod

    db_path = tmp_path / "late-bump.db"
    c1 = sqlite3.connect(str(db_path))
    c2 = sqlite3.connect(str(db_path))
    try:
        c1.execute("PRAGMA journal_mode=WAL")
        c1.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
        c1.execute(f"PRAGMA user_version = {ANALYTICS_SCHEMA_VERSION}")
        c1.commit()
        c2.execute("BEGIN")
        c2.execute("SELECT * FROM t").fetchall()
        c1.execute("PRAGMA wal_autocheckpoint = 0")
        # Write > 200 WAL frames (multiple 64-frame batches) BEFORE bumping user_version on page 1!
        c1.executemany("INSERT INTO t (body) VALUES (?)", [("a" * 3500,) for _ in range(250)])
        c1.commit()
        c1.execute(f"PRAGMA user_version = {ANALYTICS_SCHEMA_VERSION + 3}")
        c1.commit()

        info = adb_mod._inspect_sqlite_files_readonly(db_path)
        assert info.exists and info.is_sqlite and info.is_wal and not info.wal_unrecognized
        assert info.user_version == ANALYTICS_SCHEMA_VERSION + 3
    finally:
        c2.close()
        c1.close()


async def test_already_closed_analytics_driver_connect_cancel_checkin_savepoint_and_checkpoint(
    tmp_path: Path, monkeypatch
):
    """T-193 MEDIUM & LOW regressions:
    1. Cold _on_connect cancellation after the underlying aiosqlite driver is already
       closed does NOT register a dead handle in _failed/_unclosed_aborted_dbapis,
       so next checkouts succeed and dispose_analytics_engine() returns True.
    2. Checking in an already-closed analytics driver detaches it from connection_record
       so the next borrower gets a fresh live handle instead of OperationalError.
    3. Direct closed-driver savepoint recovery returns False cleanly with zero
       AttributeError or unawaited-coroutine warnings.
    4. Closing the aiosqlite driver right before checkpoint_truncate_if_idle submits
       its fenced slice returns cleanly without ValueError('Connection closed').
    """
    import warnings

    from sqlalchemy.dialects.sqlite.aiosqlite import AsyncAdapt_aiosqlite_cursor
    from sqlalchemy.util import await_only

    from app.core.analytics_db import (
        SA_OWN_SAVEPOINT_INFO_KEY,
        prove_and_rollback_sqlite_sa_tx_atomic,
    )

    db_path = tmp_path / "closed-driver-analytics.db"
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await db.init_analytics_db() is True
    try:
        assert db.engine is not None

        # --- 1. Closed driver cancelled during cold _on_connect PRAGMA user_version ---
        await db.engine.dispose()
        orig_exec = AsyncAdapt_aiosqlite_cursor.execute
        close_and_cancel_once = [True]

        def _close_then_cancel(self, operation, parameters=None):
            if (
                close_and_cancel_once[0]
                and isinstance(operation, str)
                and "PRAGMA user_version" in operation
            ):
                close_and_cancel_once[0] = False
                await_only(self._adapt_connection._connection.close())
                raise asyncio.CancelledError("cancelled after driver already closed")
            if parameters is None:
                return orig_exec(self, operation)
            return orig_exec(self, operation, parameters)

        monkeypatch.setattr(AsyncAdapt_aiosqlite_cursor, "execute", _close_then_cancel)
        with pytest.raises(asyncio.CancelledError):
            async with db.analytics_session() as s:
                await s.execute(text("SELECT 1"))
        monkeypatch.setattr(AsyncAdapt_aiosqlite_cursor, "execute", orig_exec)

        assert db.engine.sync_engine.pool.checkedout() == 0
        assert not db._unclosed_aborted_dbapis
        assert not db._failed_aborted_dbapis
        # Next checkout succeeds immediately.
        async with db.analytics_session() as s:
            assert (await s.execute(text("SELECT 1"))).scalar_one() == 1

        # --- 2 & 3. Closed driver on direct pool checkin detaches cleanly + savepoint recovery safe ---
        async with db.engine.connect() as conn:
            sync_conn = conn.sync_connection
            assert sync_conn is not None
            sync_conn.info[SA_OWN_SAVEPOINT_INFO_KEY] = "_bm_sa_own_closed"
            raw_fairy = await conn.get_raw_connection()
            await raw_fairy.driver_connection.close()

            # Direct closed-driver savepoint recovery: False, no AttributeError, no warning!
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", RuntimeWarning)
                assert await prove_and_rollback_sqlite_sa_tx_atomic(sync_conn) is False
            assert not [w for w in caught if "was never awaited" in str(w.message)]
        assert db.engine.sync_engine.pool.checkedout() == 0
        # Also test direct raw_connection checkin (bypassing ORM rollback) on a closed driver:
        # _on_checkin MUST detach the dead handle so next checkout opens a fresh live handle!
        raw_conn_proxy = await db.engine.raw_connection()
        await raw_conn_proxy.driver_connection.close()
        raw_conn_proxy.close()
        assert db.engine.sync_engine.pool.checkedout() == 0
        # Next borrower gets a brand-new working connection (NOT OperationalError: no active connection)!
        async with db.analytics_session() as s:
            assert (await s.execute(text("SELECT 1"))).scalar_one() == 1

        # --- 4. Driver closed right before checkpoint_truncate_if_idle _execute ---
        import aiosqlite

        orig_aio_exec = aiosqlite.Connection._execute
        close_before_ckpt = [True]

        async def _close_before_ckpt_exec(self, fn, *a, **kw):
            if close_before_ckpt[0] and getattr(fn, "__name__", "") == "_run_fenced_slice":
                close_before_ckpt[0] = False
                await self.close()
            return await orig_aio_exec(self, fn, *a, **kw)

        monkeypatch.setattr(aiosqlite.Connection, "_execute", _close_before_ckpt_exec)
        res_ckpt = await db.checkpoint_truncate_if_idle(
            datetime.now(UTC), budget_s=2.0
        )
        assert res_ckpt is None
        monkeypatch.setattr(aiosqlite.Connection, "_execute", orig_aio_exec)

        # Dispose MUST succeed cleanly (returns True, zero stuck aborted handles)!
        assert await db.dispose_analytics_engine(drain_timeout_s=2.0) is True
    finally:
        await db.dispose_analytics_engine()


async def test_already_closed_native_driver_with_still_exiting_worker_drains_cleanly(
    tmp_path: Path, monkeypatch
):
    """T-196 MEDIUM regression: when native sqlite3.Connection.close() already
    completed and aiosqlite acknowledged the stop sentinel, but its worker thread
    has not yet returned from Thread.run(), both cold PRAGMA user_version
    cancellation and closed-driver check-in must track the exiting worker thread
    (not mark the adapter permanently failed), wait for it during drain, and let
    dispose_analytics_engine() return True with 0 failed/unclosed handles."""
    import aiosqlite.core as aiosqlite_core
    from sqlalchemy.dialects.sqlite.aiosqlite import AsyncAdapt_aiosqlite_cursor
    from sqlalchemy.util import await_only

    orig_worker = aiosqlite_core._connection_worker_thread
    pause_next = [False]
    worker_paused = threading.Event()
    release_worker = threading.Event()

    def _pausing_worker(tx):
        orig_worker(tx)
        if pause_next[0]:
            pause_next[0] = False
            worker_paused.set()
            release_worker.wait(timeout=10.0)

    monkeypatch.setattr(aiosqlite_core, "_connection_worker_thread", _pausing_worker)

    # --- Case 1: Cold PRAGMA user_version cancellation while worker is still exiting ---
    db1 = AnalyticsDatabase(
        analytics_url=_sqlite_url(tmp_path / "exiting-connect.db"),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await db1.init_analytics_db() is True
    try:
        assert db1.engine is not None
        await db1.engine.dispose()

        orig_exec = AsyncAdapt_aiosqlite_cursor.execute
        trigger_once = [True]
        exiting_thread_ref: list[threading.Thread] = []

        def _close_then_cancel(self, operation, parameters=None):
            if (
                trigger_once[0]
                and isinstance(operation, str)
                and "PRAGMA user_version" in operation
            ):
                trigger_once[0] = False
                raw_aio = self._adapt_connection._connection
                exiting_thread_ref.append(raw_aio._thread)
                pause_next[0] = True
                await_only(raw_aio.close())
                assert worker_paused.wait(timeout=5.0)
                assert raw_aio._connection is None
                assert raw_aio._thread.is_alive() is True
                raise asyncio.CancelledError("cancelled while worker still exiting")
            if parameters is None:
                return orig_exec(self, operation)
            return orig_exec(self, operation, parameters)

        monkeypatch.setattr(AsyncAdapt_aiosqlite_cursor, "execute", _close_then_cancel)
        with pytest.raises(asyncio.CancelledError):
            async with db1.analytics_session() as s:
                await s.execute(text("SELECT 1"))
        monkeypatch.setattr(AsyncAdapt_aiosqlite_cursor, "execute", orig_exec)

        assert db1.engine.sync_engine.pool.checkedout() == 0
        assert len(db1._failed_aborted_dbapis) == 0
        assert len(db1._unclosed_aborted_dbapis) == 0
        assert len(db1._exiting_dbapi_threads) == 1

        # Next checkout works even while old exiting worker is paused.
        async with db1.analytics_session() as s:
            assert (await s.execute(text("SELECT 1"))).scalar_one() == 1

        # Dispose waits for the exiting worker thread, then returns True cleanly once released!
        dispose_task1 = asyncio.create_task(db1.dispose_analytics_engine(drain_timeout_s=2.0))
        await asyncio.sleep(0.05)
        assert not dispose_task1.done()
        release_worker.set()
        assert await dispose_task1 is True
        assert exiting_thread_ref[0].is_alive() is False
        assert len(db1._failed_aborted_dbapis) == 0
        assert len(db1._unclosed_aborted_dbapis) == 0
        assert len(db1._exiting_dbapi_threads) == 0
    finally:
        release_worker.set()
        await db1.dispose_analytics_engine()

    # --- Case 2: Closed-driver check-in while worker is still exiting (direct _on_checkin) ---
    worker_paused.clear()
    release_worker.clear()
    db2 = AnalyticsDatabase(
        analytics_url=_sqlite_url(tmp_path / "exiting-checkin.db"),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await db2.init_analytics_db() is True
    try:
        from sqlalchemy.util import greenlet_spawn

        assert db2.engine is not None
        raw_conn = await db2.engine.raw_connection()
        conn_rec = raw_conn._connection_record
        raw_aio2 = raw_conn.driver_connection
        exiting_thread2 = raw_aio2._thread
        pause_next[0] = True
        await raw_aio2.close()
        assert worker_paused.wait(timeout=5.0)
        assert raw_aio2._connection is None
        assert exiting_thread2.is_alive() is True
        # Directly check in the connection record (bypassing ORM rollback) so _on_checkin
        # observes the closed dbapi_connection with its still-exiting worker thread!
        await greenlet_spawn(conn_rec.checkin)
        raw_conn._connection_record = None
        raw_conn.dbapi_connection = None

        assert db2.engine.sync_engine.pool.checkedout() == 0
        assert conn_rec.dbapi_connection is None  # detached by _on_checkin!
        assert len(db2._failed_aborted_dbapis) == 0
        assert len(db2._unclosed_aborted_dbapis) == 0
        assert len(db2._exiting_dbapi_threads) == 1

        # Next checkout gets a fresh live handle and succeeds!
        async with db2.analytics_session() as s:
            assert (await s.execute(text("SELECT 1"))).scalar_one() == 1

        dispose_task2 = asyncio.create_task(db2.dispose_analytics_engine(drain_timeout_s=2.0))
        await asyncio.sleep(0.05)
        assert not dispose_task2.done()
        release_worker.set()
        assert await dispose_task2 is True
        assert exiting_thread2.is_alive() is False
        assert len(db2._failed_aborted_dbapis) == 0
        assert len(db2._unclosed_aborted_dbapis) == 0
        assert len(db2._exiting_dbapi_threads) == 0
    finally:
        release_worker.set()
        await db2.dispose_analytics_engine()


async def test_cold_connect_validation_error_with_failing_close_keeps_dispose_false(
    tmp_path: Path, monkeypatch
):
    """T-198 MEDIUM regression: when an ordinary cold validation error occurs in
    ``_on_connect`` and ``dbapi_connection.close()`` fails on the worker BEFORE
    native ``sqlite3.Connection.close()`` (while aiosqlite clears ``_connection``
    and stops its worker), the close failure MUST be recorded in
    ``_failed_aborted_dbapis`` / ``_unclosed_aborted_dbapis`` so
    ``dispose_analytics_engine()`` returns ``False`` repeatedly."""
    from sqlalchemy.dialects.sqlite.aiosqlite import AsyncAdapt_aiosqlite_cursor
    from sqlalchemy.exc import OperationalError as SaOperationalError

    db_path = tmp_path / "cold-close-fail.db"
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await db.init_analytics_db() is True
    retained_native: list[sqlite3.Connection] = []
    detached_aio: list[object] = []
    try:
        assert db.engine is not None
        await db.engine.dispose()  # cold pool

        orig_exec = AsyncAdapt_aiosqlite_cursor.execute
        inject_once = [True]

        def _fail_validation_and_close(self, operation, parameters=None):
            if (
                inject_once[0]
                and isinstance(operation, str)
                and "PRAGMA user_version" in operation
            ):
                inject_once[0] = False
                raw_aio = self._adapt_connection._connection
                raw_sql = raw_aio._connection
                assert raw_sql is not None
                detached_aio.append(raw_aio)
                retained_native.append(raw_sql)
                orig_aio_exec = raw_aio._execute

                async def _failing_worker_close(fn, *a, **kw):
                    if fn == raw_sql.close:
                        def _boom():
                            raise sqlite3.OperationalError("injected native close failure")

                        return await orig_aio_exec(_boom)
                    return await orig_aio_exec(fn, *a, **kw)

                raw_aio._execute = _failing_worker_close  # type: ignore[method-assign]
                raise sqlite3.OperationalError("injected PRAGMA user_version error")
            if parameters is None:
                return orig_exec(self, operation)
            return orig_exec(self, operation, parameters)

        monkeypatch.setattr(AsyncAdapt_aiosqlite_cursor, "execute", _fail_validation_and_close)
        with pytest.raises((sqlite3.OperationalError, SaOperationalError), match="PRAGMA user_version"):
            async with db.analytics_session() as s:
                await s.execute(text("SELECT 1"))
        monkeypatch.setattr(AsyncAdapt_aiosqlite_cursor, "execute", orig_exec)

        # Wait for aiosqlite's worker thread to stop after clearing _connection = None.
        raw_aio = detached_aio[0]
        for _ in range(100):
            if not raw_aio._thread.is_alive():  # type: ignore[attr-defined]
                break
            await asyncio.sleep(0.01)
        assert raw_aio._connection is None  # type: ignore[attr-defined]
        assert raw_aio._thread.is_alive() is False  # type: ignore[attr-defined]
        assert db.engine.sync_engine.pool.checkedout() == 0

        # Close failure MUST be recorded (NOT masked as clean exit) and dispose MUST return False!
        assert len(db._failed_aborted_dbapis) == 1
        assert len(db._unclosed_aborted_dbapis) == 1
        assert await db.dispose_analytics_engine(drain_timeout_s=0.2, cancel_wait_s=0.1) is False
        assert await db.dispose_analytics_engine(drain_timeout_s=0.1, cancel_wait_s=0.1) is False
    finally:
        retained_native.clear()


async def test_maintenance_truncate_checkpoint(tmp_path: Path):
    db_path = tmp_path / "wal-trunc.db"
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await db.init_analytics_db() is True
    try:
        async with db.analytics_session() as session:
            for i in range(50):
                session.add(AnalyticsMeta(key=f"k:{i}", value=i))
            await session.commit()

        wal_path = Path(f"{db_path}-wal")
        assert wal_path.exists() and wal_path.stat().st_size > 0

        busy, _log, _ckpt = await db.checkpoint_truncate(budget_s=5.0)
        assert busy == 0
        assert not wal_path.exists() or wal_path.stat().st_size == 0
    finally:
        await db.dispose_analytics_engine()


# ---- Task 1.3 & 6.4: Primary DB diff + RFC 4122 UUID4 triggers (5,000 rows) -


def _build_pre_identity_primary_db(db_path: Path) -> None:
    """Create a primary SQLite DB matching Base.metadata WITHOUT the 3 identity cols."""
    import app.models  # noqa: F401

    identity_cols = {
        ("users", "subject_id"),
        ("groups", "uuid"),
        ("scheduled_jobs", "incarnation"),
    }
    identity_indexes = {
        "ix_users_subject_id",
        "ix_groups_uuid",
        "ix_scheduled_jobs_incarnation",
    }

    conn = sqlite3.connect(str(db_path))
    try:
        dialect = sqlite_dialect.dialect()
        from sqlalchemy import MetaData, Table

        # Clone metadata stripping ONLY the three new identity columns & their indexes.
        stripped = MetaData()
        for table in Base.metadata.sorted_tables:
            cols = [
                col._copy()
                for col in table.columns
                if (table.name, col.name) not in identity_cols
            ]
            # Preserve non-identity constraints/indexes cleanly.
            tbl = Table(table.name, stripped, *cols)
            ddl = str(CreateTable(tbl, if_not_exists=True).compile(dialect=dialect))
            conn.execute(ddl)
            for idx in table.indexes:
                if idx.name in identity_indexes:
                    continue
                idx_ddl = str(CreateIndex(idx, if_not_exists=True).compile(dialect=dialect))
                conn.execute(idx_ddl)

        # Seed legacy rows before migration.
        conn.execute(
            "INSERT INTO users (username, hashed_password, is_active) VALUES ('u1', 'h', 1), ('u2', 'h', 1)"
        )
        conn.execute(
            "INSERT INTO groups (user_id, type, name) VALUES (1, 'cn_stock', 'g1'), (2, 'etf', 'g2')"
        )
        conn.execute(
            "INSERT INTO scheduled_jobs (name, job_name, frequency, trigger_kind, trigger_params, params, channels, enabled) "
            "VALUES ('j1', 'ma_streak', '1d', 'fixed_time', '{}', '{}', '[]', 1),"
            "       ('j2', 'ma_streak', '1d', 'fixed_time', '{}', '{}', '[]', 1)"
        )
        conn.commit()
    finally:
        conn.close()


def _schema_snapshot(conn: sqlite3.Connection) -> tuple[dict[str, list[str]], dict[str, set[str]]]:
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    cols_by_table = {
        t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})").fetchall()]
        for t in tables
    }
    objects_by_type: dict[str, set[str]] = {"table": set(), "index": set(), "trigger": set()}
    for obj_type, name in conn.execute(
        "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
    ).fetchall():
        if obj_type in objects_by_type:
            objects_by_type[obj_type].add(name)
    return cols_by_table, objects_by_type


def test_primary_db_diff_only_three_identity_columns_indexes_triggers_and_5000_uuid4s(
    tmp_path: Path, monkeypatch
):
    from sqlalchemy import create_engine

    db_path = tmp_path / "legacy-primary.db"
    _build_pre_identity_primary_db(db_path)

    raw = sqlite3.connect(str(db_path))
    before_cols, before_objs = _schema_snapshot(raw)
    raw.close()

    warnings: list[tuple[str, dict]] = []
    import app.core.database as db_mod

    monkeypatch.setattr(
        db_mod.logger, "warning", lambda event, **kw: warnings.append((event, kw))
    )

    eng = create_engine(f"sqlite:///{db_path}")
    try:
        with eng.begin() as conn:
            _add_missing_columns(conn)
    finally:
        eng.dispose()

    raw = sqlite3.connect(str(db_path))
    try:
        after_cols, after_objs = _schema_snapshot(raw)

        # 1. Exact schema diff: ONLY 3 columns, 3 unique indexes, 3 triggers; 0 new tables.
        assert after_objs["table"] - before_objs["table"] == set()
        assert before_objs["table"] - after_objs["table"] == set()
        assert after_objs["index"] - before_objs["index"] == {
            "ix_users_subject_id",
            "ix_groups_uuid",
            "ix_scheduled_jobs_incarnation",
        }
        assert after_objs["trigger"] - before_objs["trigger"] == {
            "trg_users_subject_id_fill",
            "trg_groups_uuid_fill",
            "trg_scheduled_jobs_incarnation_fill",
        }
        added_cols = {
            (t, c)
            for t, cols in after_cols.items()
            for c in cols
            if c not in before_cols.get(t, [])
        }
        removed_cols = {
            (t, c)
            for t, cols in before_cols.items()
            for c in cols
            if c not in after_cols.get(t, [])
        }
        assert removed_cols == set()
        assert added_cols == {
            ("users", "subject_id"),
            ("groups", "uuid"),
            ("scheduled_jobs", "incarnation"),
        }

        # Verify all 3 indexes are UNIQUE and trigger SQL obeys RFC 4122 UUID4 rules
        # (never formats raw randomblob(16), never uses abs(random())).
        for tbl, idx_name in (
            ("users", "ix_users_subject_id"),
            ("groups", "ix_groups_uuid"),
            ("scheduled_jobs", "ix_scheduled_jobs_incarnation"),
        ):
            idx_list = {r[1]: r[2] for r in raw.execute(f"PRAGMA index_list({tbl})").fetchall()}
            assert idx_list[idx_name] == 1  # unique == 1

        for trg_name in (
            "trg_users_subject_id_fill",
            "trg_groups_uuid_fill",
            "trg_scheduled_jobs_incarnation_fill",
        ):
            trg_sql = raw.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?",
                (trg_name,),
            ).fetchone()[0]
            low = trg_sql.lower()
            assert "abs(" not in low
            assert "randomblob(16)" not in low
            assert "random() & 3" in low

        # Verify legacy market-wide tables stayed in primary DB and were NOT migrated.
        from app.core.analytics_db import AnalyticsBase

        for kept_tbl in ("trend_state", "ma_proximity_state", "relative_strength_map"):
            assert kept_tbl in after_objs["table"]
            assert kept_tbl not in AnalyticsBase.metadata.tables

        # 2. Pre-existing rows were backfilled with distinct valid UUID4s.
        for tbl, col in (
            ("users", "subject_id"),
            ("groups", "uuid"),
            ("scheduled_jobs", "incarnation"),
        ):
            vals = [r[0] for r in raw.execute(f"SELECT {col} FROM {tbl}").fetchall()]
            assert len(vals) == 2 and len(set(vals)) == 2
            for v in vals:
                u = uuid.UUID(v)
                assert u.version == 4 and u.variant == uuid.RFC_4122 and str(u) == v

        # 3. Startup NULL detection backfills and logs a warning.
        warnings.clear()
        raw.execute("UPDATE users SET subject_id = NULL WHERE id = 1")
        raw.commit()
        eng2 = create_engine(f"sqlite:///{db_path}")
        try:
            with eng2.begin() as conn:
                _add_missing_columns(conn)
        finally:
            eng2.dispose()
        repaired = raw.execute("SELECT subject_id FROM users WHERE id = 1").fetchone()[0]
        assert repaired is not None and uuid.UUID(repaired).version == 4
        assert any(
            ev == "primary_db.identity_null_backfilled" and kw.get("table") == "users"
            for ev, kw in warnings
        )

        # 4. Legacy/rollback writer 5,000-insert RFC 4122 UUID4 trigger test per table.
        n = 5000
        raw.execute("BEGIN")
        raw.executemany(
            "INSERT INTO users (username, hashed_password, is_active) VALUES (?, 'h', 1)",
            [(f"legacy_u_{i}",) for i in range(n)],
        )
        raw.executemany(
            "INSERT INTO groups (user_id, type, name) VALUES (1, 'cn_stock', ?)",
            [(f"legacy_g_{i}",) for i in range(n)],
        )
        raw.executemany(
            "INSERT INTO scheduled_jobs "
            "(name, job_name, frequency, trigger_kind, trigger_params, params, channels, enabled) "
            "VALUES (?, 'ma_streak', '1d', 'fixed_time', '{}', '{}', '[]', 1)",
            [(f"legacy_j_{i}",) for i in range(n)],
        )
        raw.execute("COMMIT")

        for tbl, col, prefix in (
            ("users", "subject_id", "username LIKE 'legacy_u_%'"),
            ("groups", "uuid", "name LIKE 'legacy_g_%'"),
            ("scheduled_jobs", "incarnation", "name LIKE 'legacy_j_%'"),
        ):
            vals = [r[0] for r in raw.execute(f"SELECT {col} FROM {tbl} WHERE {prefix}").fetchall()]
            assert len(vals) == n
            assert len(set(vals)) == n
            for v in vals:
                assert isinstance(v, str)
                u = uuid.UUID(v)
                assert u.version == 4
                assert u.variant == uuid.RFC_4122
                assert str(u) == v
    finally:
        raw.close()


async def test_crud_update_job_never_overwrites_incarnation():
    from app.core.database import async_session, init_db
    from app.crud.scheduled_job import create_job, update_job
    from app.services.scheduler.jobs import bootstrap_jobs

    bootstrap_jobs()
    await init_db()
    async with async_session() as db:
        await db.execute(delete(ScheduledJob).where(ScheduledJob.name == "inc-immut"))
        await db.commit()
        job = await create_job(
            db,
            name="inc-immut",
            job_name="trend_streak_scan",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"time": "15:05"},
            params={"scope_type": "cn_stock"},
        )
        orig = job.incarnation
        assert orig and uuid.UUID(orig).version == 4
        updated = await update_job(db, job, name="inc-immut-2", incarnation="00000000-0000-4000-8000-000000000000")
        assert updated.incarnation == orig
        await db.execute(delete(ScheduledJob).where(ScheduledJob.id == job.id))
        await db.commit()


# ---- Task 1.9: audited roster override script -------------------------------


async def test_roster_override_script_supersedes_atomically_and_serializes(tmp_path: Path):
    db_path = tmp_path / "override-analytics.db"
    db = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await db.init_analytics_db() is True
    await db.dispose_analytics_engine()

    # Override 1 (no prior anchor, configured baseline 2900).
    r1 = create_roster_override(
        db_path,
        scope_key="scope:cn_stock:exchange",
        exchange="SZSE",
        count=2800,
        reason="verified delistings batch 1",
        by="alice",
        config_baseline_value=2900,
    )
    assert r1.override_id == 1
    assert r1.prior_anchor is None
    assert r1.new_anchor == 2800
    assert r1.superseded_ids == ()

    # Override 2 while Override 1 is still pending -> supersedes O1 first, no unique violation.
    r2 = create_roster_override(
        db_path,
        scope_key="scope:cn_stock:exchange",
        exchange="SZSE",
        count=2750,
        reason="verified delistings batch 2",
        by="bob",
        config_baseline_value=2900,
    )
    assert r2.override_id == 2
    assert r2.prior_anchor == 2800
    assert r2.new_anchor == 2750
    assert r2.superseded_ids == (1,)

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT override_id, prior_anchor, new_anchor, superseded_by, superseded_at, consumed_by_run_id "
            "FROM daily_indicator_roster_overrides ORDER BY override_id"
        ).fetchall()
        assert len(rows) == 2
        assert rows[0][0] == 1 and rows[0][3] == 2 and rows[0][4] is not None
        assert rows[1][0] == 2 and rows[1][1] == 2800 and rows[1][2] == 2750 and rows[1][3] is None
        meta = dict(conn.execute("SELECT key, value FROM analytics_meta").fetchall())
        assert meta["roster_anchor:cn_stock:SZSE"] == 2750
        assert meta["roster_config_seen:cn_stock:SZSE"] == 2900
    finally:
        conn.close()

    # Two concurrent CLI invocations serialize cleanly under BEGIN IMMEDIATE.
    cmd_a = [
        sys.executable,
        "-m",
        "scripts.indicator_roster_override",
        "--db-path",
        str(db_path),
        "--scope-key",
        "scope:cn_stock:exchange",
        "--exchange",
        "SZSE",
        "--count",
        "2700",
        "--reason",
        "concurrent A",
        "--by",
        "alice",
    ]
    cmd_b = [
        sys.executable,
        "-m",
        "scripts.indicator_roster_override",
        "--db-path",
        str(db_path),
        "--scope-key",
        "scope:cn_stock:exchange",
        "--exchange",
        "SZSE",
        "--count",
        "2680",
        "--reason",
        "concurrent B",
        "--by",
        "bob",
    ]
    p_a, p_b = await asyncio.gather(
        asyncio.create_subprocess_exec(
            *cmd_a, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        ),
        asyncio.create_subprocess_exec(
            *cmd_b, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        ),
    )
    (out_a, err_a), (out_b, err_b) = await asyncio.gather(
        asyncio.wait_for(p_a.communicate(), timeout=20.0),
        asyncio.wait_for(p_b.communicate(), timeout=20.0),
    )
    assert p_a.returncode == 0, (out_a.decode(), err_a.decode())
    assert p_b.returncode == 0, (out_b.decode(), err_b.decode())

    conn = sqlite3.connect(str(db_path))
    try:
        pending = conn.execute(
            "SELECT override_id, new_anchor FROM daily_indicator_roster_overrides "
            "WHERE domain = 'cn_stock' AND exchange = 'SZSE' "
            "  AND consumed_by_run_id IS NULL AND superseded_by IS NULL"
        ).fetchall()
        assert len(pending) == 1
        assert pending[0][0] == 4
        active_anchor = conn.execute(
            "SELECT value FROM analytics_meta WHERE key = 'roster_anchor:cn_stock:SZSE'"
        ).fetchone()[0]
        assert active_anchor == pending[0][1]
    finally:
        conn.close()


# ---- Task 1.5: scheduler ManualOrigin.incarnation, IntentOrigin, CAS restore -


async def test_scheduler_incarnation_fence_mid_handler_replacement_and_intent_origin(
    tmp_path: Path, monkeypatch
):
    from app.core import analytics_db as adb_mod
    from app.core.database import async_session, init_db
    from app.scheduler.manager import SchedulerManager
    from app.services.scheduler import runner
    from app.services.scheduler.registry import job_registry

    await init_db()

    # Point module-level analytics DB to a fresh tmp_path DB for this test.
    test_adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(tmp_path / "sched-analytics.db"),
        primary_url=get_settings().database_url,
        rate_limit_db_path=get_settings().rate_limit_db_path,
    )
    assert await test_adb.init_analytics_db() is True
    monkeypatch.setattr(adb_mod, "_default_db", test_adb)

    saved_jobs = dict(job_registry._jobs)
    called_with: list[tuple[int | None, object]] = []

    try:
        @job_registry.job(name="_test_t74_echo", label="T74")
        async def _echo(ctx, state, **_):
            called_with.append((ctx.job_id, ctx.origin))
            return {"state": state, "payload": None}

        async with async_session() as db:
            await db.execute(delete(JobRun))
            await db.execute(delete(ScheduledJob))
            parent = ScheduledJob(
                name="P",
                job_name="_test_t74_echo",
                frequency="1d",
                trigger_kind="fixed_time",
                trigger_params={"time": "15:00"},
                params={},
                channels=[],
                enabled=True,
            )
            db.add(parent)
            await db.flush()
            child = ScheduledJob(
                name="C",
                job_name="_test_t74_echo",
                frequency="1d",
                trigger_kind="after_job",
                trigger_params={"parent_id": parent.id},
                params={},
                channels=[],
                enabled=True,
            )
            db.add(child)
            await db.commit()
            parent_id, parent_inc = parent.id, parent.incarnation
            child_id, child_inc = child.id, child.incarnation

        # 1. Stale ManualOrigin.incarnation -> skipped/job_replaced, no handler, no fan-out.
        chained: list[tuple] = []
        rt = runner.JobRuntime(
            kline=None,  # type: ignore[arg-type]
            settings=get_settings(),
            start_chained=lambda cid, depth, *orig: chained.append((cid, depth, orig)),
        )
        await runner.run_job(
            parent_id,
            rt,
            origin=runner.ManualOrigin(1, "u", incarnation="wrong-inc"),
        )
        assert called_with == []
        assert chained == []
        async with async_session() as db:
            runs = (
                await db.execute(select(JobRun).where(JobRun.job_id == parent_id))
            ).scalars().all()
            assert [(r.status, r.error) for r in runs] == [("skipped", "job_replaced")]

        # 2. Matching ManualOrigin -> handler sees ctx.job_id, child gets child's own incarnation.
        await runner.run_job(
            parent_id,
            rt,
            origin=runner.ManualOrigin(7, "alice", incarnation=parent_inc),
        )
        assert called_with == [
            (parent_id, runner.ManualOrigin(7, "alice", incarnation=parent_inc))
        ]
        assert chained == [
            (child_id, 1, (runner.ManualOrigin(7, "alice", incarnation=child_inc),))
        ]

        # 3. Parent deleted & recreated on the SAME id mid-handler -> 0 children fanned out!
        called_with.clear()
        chained.clear()

        @job_registry.job(name="_test_t74_replace_self", label="T74 replace")
        async def _replace_self(ctx, state, **_):
            async with async_session() as other:
                await other.execute(
                    text("DELETE FROM scheduled_jobs WHERE id = :jid"), {"jid": ctx.job_id}
                )
                await other.execute(
                    text(
                        "INSERT INTO scheduled_jobs "
                        "(id, name, job_name, frequency, trigger_kind, trigger_params, params, channels, enabled, incarnation) "
                        "VALUES (:jid, 'P2', '_test_t74_replace_self', '1d', 'fixed_time', '{\"time\":\"15:00\"}', '{}', '[]', 1, :new_inc)"
                    ),
                    {"jid": ctx.job_id, "new_inc": str(uuid.uuid4())},
                )
                await other.commit()
            return {"state": state, "payload": None}

        async with async_session() as db:
            p_row = await db.get(ScheduledJob, parent_id)
            p_row.job_name = "_test_t74_replace_self"
            await db.commit()
            p_inc_before = p_row.incarnation

        await runner.run_job(
            parent_id,
            rt,
            origin=runner.ManualOrigin(7, "alice", incarnation=p_inc_before),
        )
        assert chained == []

        # 4. IntentOrigin live check, mismatch, stale token vs re-dispatched token, and None child origin.
        @job_registry.job(name="daily_indicators_scan", label="test scan")
        async def _fake_scan(ctx, state, **_):
            called_with.append((ctx.job_id, ctx.origin))
            return {"state": state, "payload": None}

        async with async_session() as db:
            scan_job = ScheduledJob(
                name="S",
                job_name="daily_indicators_scan",
                frequency="1d",
                trigger_kind="fixed_time",
                trigger_params={"time": "15:43"},
                params={"scope_type": "cn_stock"},
                channels=[],
                enabled=True,
            )
            db.add(scan_job)
            await db.flush()
            scan_child = ScheduledJob(
                name="SC",
                job_name="_test_t74_echo",
                frequency="1d",
                trigger_kind="after_job",
                trigger_params={"parent_id": scan_job.id},
                params={},
                channels=[],
                enabled=True,
            )
            db.add(scan_child)
            await db.commit()
            scan_id = scan_job.id
            scan_child_id = scan_child.id
            scan_fp = runner.job_fingerprint(scan_job)
            assert scan_fp is not None

        tok_a = str(uuid.uuid4())
        tok_b = str(uuid.uuid4())
        async with test_adb.analytics_session() as adb:
            intent = DailyIndicatorRetryIntent(
                run_id=1,
                session_date=date(2026, 12, 14),
                scope_key="scope:cn_stock:catalogue",
                kind="reconcile",
                job_id=scan_id,
                job_fingerprint=scan_fp,
                seq=1,
                state="dispatching",
                dispatch_token=tok_b,
            )
            adb.add(intent)
            await adb.commit()
            intent_id = intent.intent_id

        # Stale token A runs after re-dispatch with token B -> skipped/intent_mismatch, B untouched!
        called_with.clear()
        chained.clear()
        stale_origin = runner.IntentOrigin(
            intent_id=intent_id,
            dispatch_token=tok_a,
            job_id=scan_id,
            job_fingerprint=scan_fp,
            session_date=date(2026, 12, 14),
            scope_key="scope:cn_stock:catalogue",
            kind="reconcile",
        )
        await runner.run_job(scan_id, rt, origin=stale_origin)
        assert called_with == []
        assert chained == []
        async with test_adb.analytics_session() as adb:
            row = await adb.get(DailyIndicatorRetryIntent, intent_id)
            assert row.state == "dispatching" and row.dispatch_token == tok_b

        # Live token B runs -> handler called, after_job child receives NO origin (scheduled).
        live_origin = runner.IntentOrigin(
            intent_id=intent_id,
            dispatch_token=tok_b,
            job_id=scan_id,
            job_fingerprint=scan_fp,
            session_date=date(2026, 12, 14),
            scope_key="scope:cn_stock:catalogue",
            kind="reconcile",
        )
        await runner.run_job(scan_id, rt, origin=live_origin)
        assert called_with == [(scan_id, live_origin)]
        assert chained == [(scan_child_id, 1, ())]

        # 5. SchedulerManager: run_now accepts IntentOrigin; reconcile preserves/restores
        # manual marker without polluting a replaced incarnation.
        sched = AsyncIOScheduler(timezone=ZoneInfo("Asia/Shanghai"))
        mgr = SchedulerManager(sched, rt)
        async with async_session() as db:
            sj = await db.get(ScheduledJob, scan_id)
            assert mgr.run_now(sj, origin=live_origin) is True
            assert mgr.run_now(sj, origin=live_origin) is False  # deduped
            now_stamp = datetime.now(UTC).replace(tzinfo=None)
            sj.run_requested_at = now_stamp
            sj.run_requested_by = "alice"
            sj.run_requested_by_id = 7
            await db.commit()

        # While intent one-shot is queued, reconcile leaves the manual marker untouched.
        await mgr.reconcile()
        async with async_session() as db:
            sj = await db.get(ScheduledJob, scan_id)
            assert sj.run_requested_at == now_stamp
            assert sj.run_requested_by == "alice"

        # Clear queued intent; inject _fire_now returning False -> marker restored via CAS.
        mgr._manual_queued.clear()
        monkeypatch.setattr(mgr, "_fire_now", lambda *_a, **_kw: False)
        await mgr.reconcile()
        async with async_session() as db:
            sj = await db.get(ScheduledJob, scan_id)
            assert sj.run_requested_at == now_stamp
            assert sj.run_requested_by == "alice"
            assert sj.run_requested_by_id == 7

        # If the row is replaced on the same id between claim and restore, restore CAS
        # affects 0 rows (new incarnation stays clean).
        def _replace_then_fail(job, _origin=None):
            conn = sqlite3.connect(str(Path(get_settings().database_url.split("///", 1)[1])))
            try:
                conn.execute(
                    "UPDATE scheduled_jobs SET incarnation = ? WHERE id = ?",
                    (str(uuid.uuid4()), job.id),
                )
                conn.commit()
            finally:
                conn.close()
            return False

        monkeypatch.setattr(mgr, "_fire_now", _replace_then_fail)
        await mgr.reconcile()
        async with async_session() as db:
            sj = await db.get(ScheduledJob, scan_id)
            assert sj.run_requested_at is None
            assert sj.run_requested_by is None
    finally:
        job_registry._jobs.clear()
        job_registry._jobs.update(saved_jobs)
        await test_adb.dispose_analytics_engine()


async def test_intent_origin_rechecks_primary_job_after_analytics_await(
    tmp_path: Path, monkeypatch
):
    """Replacing ScheduledJob on the same id during the analytics intent await
    MUST NOT run the old handler or clobber the replacement row's state."""
    from app.core import analytics_db as adb_mod
    from app.core.database import async_session, init_db
    from app.services.scheduler import runner
    from app.services.scheduler.registry import job_registry

    await init_db()
    test_adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(tmp_path / "toctou-analytics.db"),
        primary_url=get_settings().database_url,
        rate_limit_db_path=get_settings().rate_limit_db_path,
    )
    assert await test_adb.init_analytics_db() is True
    monkeypatch.setattr(adb_mod, "_default_db", test_adb)

    saved_jobs = dict(job_registry._jobs)
    ran: list[str] = []
    chained: list[tuple] = []

    try:
        @job_registry.job(name="daily_indicators_scan", label="scan")
        async def _scan(ctx, state, **_):
            ran.append("scan")
            return {"state": {"clobbered": True}, "payload": None}

        @job_registry.job(name="_test_t77_other", label="other")
        async def _other(ctx, state, **_):
            ran.append("other")
            return {"state": {"other": True}, "payload": None}

        async with async_session() as db:
            await db.execute(delete(JobRun))
            await db.execute(delete(ScheduledJob))
            job = ScheduledJob(
                name="orig",
                job_name="daily_indicators_scan",
                frequency="1d",
                trigger_kind="fixed_time",
                trigger_params={"time": "15:43"},
                params={"scope_type": "cn_stock"},
                channels=[],
                enabled=True,
            )
            db.add(job)
            await db.flush()
            child = ScheduledJob(
                name="child",
                job_name="_test_t77_other",
                frequency="1d",
                trigger_kind="after_job",
                trigger_params={"parent_id": job.id},
                params={},
                channels=[],
                enabled=True,
            )
            db.add(child)
            await db.commit()
            jid = job.id
            fp = runner.job_fingerprint(job)
            assert fp is not None

        tok = str(uuid.uuid4())
        async with test_adb.analytics_session() as adb:
            intent = DailyIndicatorRetryIntent(
                run_id=10,
                session_date=date(2026, 12, 14),
                scope_key="scope:cn_stock:catalogue",
                kind="reconcile",
                job_id=jid,
                job_fingerprint=fp,
                seq=1,
                state="dispatching",
                dispatch_token=tok,
            )
            adb.add(intent)
            await adb.commit()
            intent_id = intent.intent_id

        orig_inspect = runner._inspect_intent

        async def _inspect_then_replace(origin):
            res = await orig_inspect(origin)
            # Replace the primary DB row on the exact same id DURING the analytics await.
            async with async_session() as other:
                await other.execute(
                    text("DELETE FROM scheduled_jobs WHERE id = :jid"), {"jid": jid}
                )
                await other.execute(
                    text(
                        "INSERT INTO scheduled_jobs "
                        "(id, name, job_name, frequency, trigger_kind, trigger_params, params, "
                        " channels, enabled, last_state, incarnation) "
                        "VALUES (:jid, 'replacement', '_test_t77_other', '1d', 'fixed_time', "
                        " '{\"time\":\"15:43\"}', '{}', '[]', 1, '{\"sentinel\":\"keep\"}', :inc)"
                    ),
                    {"jid": jid, "inc": str(uuid.uuid4())},
                )
                await other.commit()
            return res

        monkeypatch.setattr(runner, "_inspect_intent", _inspect_then_replace)

        rt = runner.JobRuntime(
            kline=None,  # type: ignore[arg-type]
            settings=get_settings(),
            start_chained=lambda cid, depth, *orig: chained.append((cid, depth, orig)),
        )
        origin = runner.IntentOrigin(
            intent_id=intent_id,
            dispatch_token=tok,
            job_id=jid,
            job_fingerprint=fp,
            session_date=date(2026, 12, 14),
            scope_key="scope:cn_stock:catalogue",
            kind="reconcile",
        )
        await runner.run_job(jid, rt, origin=origin)

        assert ran == []
        assert chained == []
        async with async_session() as db:
            new_row = await db.get(ScheduledJob, jid)
            assert new_row.name == "replacement"
            assert new_row.last_state == {"sentinel": "keep"}
            runs = (
                await db.execute(select(JobRun).where(JobRun.job_id == jid))
            ).scalars().all()
            assert [(r.status, r.error) for r in runs] == [("skipped", "intent_mismatch")]
        async with test_adb.analytics_session() as adb:
            row = await adb.get(DailyIndicatorRetryIntent, intent_id)
            assert row.state == "rejected" and row.reject_reason == "intent_mismatch"
    finally:
        job_registry._jobs.clear()
        job_registry._jobs.update(saved_jobs)
        await test_adb.dispose_analytics_engine()


async def test_null_incarnation_fails_closed_and_enqueue_error_restores_marker(monkeypatch):
    from app.core.database import async_session, init_db
    from app.scheduler.manager import SchedulerManager
    from app.services.scheduler import runner
    from app.services.scheduler.registry import job_registry

    await init_db()
    saved_jobs = dict(job_registry._jobs)
    chained: list[tuple] = []

    try:
        @job_registry.job(name="_test_t77_noop", label="noop")
        async def _noop(ctx, state, **_):
            return {"state": state, "payload": None}

        now_stamp = datetime.now(UTC).replace(tzinfo=None)
        async with async_session() as db:
            await db.execute(delete(JobRun))
            await db.execute(delete(ScheduledJob))
            parent = ScheduledJob(
                name="valid-parent",
                job_name="_test_t77_noop",
                frequency="1d",
                trigger_kind="fixed_time",
                trigger_params={"time": "15:00"},
                params={},
                channels=[],
                enabled=True,
                run_requested_at=now_stamp,
                run_requested_by="alice",
                run_requested_by_id=9,
            )
            db.add(parent)
            await db.flush()
            null_job = ScheduledJob(
                name="null-inc-job",
                job_name="_test_t77_noop",
                frequency="1d",
                trigger_kind="fixed_time",
                trigger_params={"time": "15:00"},
                params={},
                channels=[],
                enabled=True,
                run_requested_at=now_stamp,
                run_requested_by="bob",
                run_requested_by_id=10,
            )
            null_child = ScheduledJob(
                name="null-inc-child",
                job_name="_test_t77_noop",
                frequency="1d",
                trigger_kind="after_job",
                trigger_params={"parent_id": parent.id},
                params={},
                channels=[],
                enabled=True,
            )
            db.add_all([null_job, null_child])
            await db.flush()
            parent_id, parent_inc = parent.id, parent.incarnation
            null_job_id, null_child_id = null_job.id, null_child.id
            await db.execute(
                text("UPDATE scheduled_jobs SET incarnation = NULL WHERE id IN (:a, :b)"),
                {"a": null_job_id, "b": null_child_id},
            )
            await db.commit()

        rt = runner.JobRuntime(
            kline=None,  # type: ignore[arg-type]
            settings=get_settings(),
            start_chained=lambda cid, depth, *orig: chained.append((cid, depth, orig)),
        )
        sched = AsyncIOScheduler(timezone=ZoneInfo("Asia/Shanghai"))
        mgr = SchedulerManager(sched, rt)

        # 1. Child with persisted NULL incarnation is NOT fanned out for ManualOrigin parent.
        await runner.run_job(
            parent_id,
            rt,
            origin=runner.ManualOrigin(9, "alice", incarnation=parent_inc),
        )
        assert chained == []

        # 2. run_now() on a row with NULL incarnation refuses BOTH default origin=None
        #    AND an explicit 2-arg ManualOrigin(user_id, requester).
        async with async_session() as db:
            nj = await db.get(ScheduledJob, null_job_id)
            assert mgr.run_now(nj) is False
            assert mgr.run_now(nj, runner.ManualOrigin(10, "bob")) is False
            assert null_job_id not in mgr._manual_queued

        # 2b. run_now(valid_row, ManualOrigin(uid, req)) binds valid_row.incarnation so
        #     a subsequent same-ID replacement skips with job_replaced instead of executing!
        async with async_session() as db:
            p_valid = await db.get(ScheduledJob, parent_id)
            assert mgr.run_now(p_valid, runner.ManualOrigin(9, "alice")) is True
        shots = [j for j in sched.get_jobs() if j.id.startswith(f"run-{parent_id}-")]
        assert len(shots) == 1
        assert shots[0].args[1] == runner.ManualOrigin(9, "alice", incarnation=parent_inc)
        sched.remove_job(shots[0].id)
        mgr._manual_queued.pop(parent_id, None)

        # 3. Enqueue error during reconcile removes provisional busy entry AND restores marker.
        real_add_job = sched.add_job

        def _boom_on_one_shot(*args, **kwargs):
            if str(kwargs.get("id", "")).startswith("run-"):
                raise RuntimeError("injected enqueue failure")
            return real_add_job(*args, **kwargs)

        monkeypatch.setattr(sched, "add_job", _boom_on_one_shot)
        await mgr.reconcile()

        # No phantom busy entry; valid parent's marker restored; NULL-incarnation job never claimed.
        assert parent_id not in mgr._manual_queued
        assert null_job_id not in mgr._manual_queued
        async with async_session() as db:
            p = await db.get(ScheduledJob, parent_id)
            nj = await db.get(ScheduledJob, null_job_id)
            assert p.run_requested_at == now_stamp
            assert p.run_requested_by == "alice"
            assert p.run_requested_by_id == 9
            assert nj.run_requested_at == now_stamp
            assert nj.run_requested_by == "bob"

        # Once add_job recovers, reconcile claims & queues the valid parent (still skips NULL row).
        monkeypatch.setattr(sched, "add_job", real_add_job)
        await mgr.reconcile()
        assert parent_id in mgr._manual_queued
        assert null_job_id not in mgr._manual_queued
        async with async_session() as db:
            p = await db.get(ScheduledJob, parent_id)
            nj = await db.get(ScheduledJob, null_job_id)
            assert p.run_requested_at is None
            assert nj.run_requested_at == now_stamp
    finally:
        job_registry._jobs.clear()
        job_registry._jobs.update(saved_jobs)
