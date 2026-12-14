"""Tests for compressed strategy storage, slim historical views, run pruning, WAL pragmas, and compaction."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import inspect, select, text

from app.core.compressed_json import dumps_compressed_json, loads_compressed_json
from app.core.config import Settings, get_settings
from app.core.database import async_session, engine
from app.crud.strategy import get_run as crud_get_run
from app.crud.strategy import list_day_views_raw, list_runs
from app.models.strategy import StrategyDay, StrategyRun
from app.scheduler.strategies import StrategyRunner
from app.services.strategy.presentation import build_history_view, committed_views, history_json, slim_day_view
from app.services.strategy.runtime import StrategySpec, evaluate, resolve_pool, stored_book
from scripts.compact_strategy_db import compact_strategy_db
from tests.strategy_helpers import (
    CODES,
    FakeMarketData,
    at,
    daily_frames,
    fixed_clock,
    insert_strategy,
    reset_strategy_tables,
)

FRAMES = daily_frames(n=160)
DATES = [d.date() for d in FRAMES[CODES[0]].index]


@pytest.fixture(autouse=True)
async def _db():
    await reset_strategy_tables()
    yield


def _until(day: date, frames=FRAMES) -> dict:
    return {c: f[f.index.normalize() <= pd.Timestamp(day)] for c, f in frames.items()}


def _moment(day: date, hh=15, mm=30) -> datetime:
    return datetime.combine(day, time(hh, mm, 0))


def _runner(data, moment, *, settings: Settings | None = None) -> StrategyRunner:
    return StrategyRunner(
        settings or get_settings(),
        market_data=lambda: data,
        clock=fixed_clock(moment),
        sleep=lambda s: None,
        reread_delay=0,
    )


async def _stored_days(sid: int) -> list[StrategyDay]:
    async with async_session() as db:
        return list(
            (await db.execute(select(StrategyDay).where(StrategyDay.strategy_id == sid).order_by(StrategyDay.date)))
            .scalars()
        )


# --------------------------------------------------------------------------- CompressedJSON & slim_day_view


def test_compressed_json_round_trip_and_non_finite_fallback():
    sample = {"name": "纳指ETF", "scores": [1.23, None, True, False], "nested": {"k": "中文"}}
    blob = dumps_compressed_json(sample)
    assert isinstance(blob, bytes)
    assert loads_compressed_json(blob) == sample
    assert loads_compressed_json(memoryview(blob)) == sample
    assert loads_compressed_json(bytearray(blob)) == sample
    # Raw JSON text (legacy/test rows) decodes transparently too.
    assert loads_compressed_json(json.dumps(sample)) == sample
    assert loads_compressed_json(None) is None

    # Non-finite floats fall back to to_jsonable -> None.
    dirty = {"a": float("nan"), "b": float("inf"), "c": -float("inf"), "ok": 42}
    assert loads_compressed_json(dumps_compressed_json(dirty)) == {"a": None, "b": None, "c": None, "ok": 42}


async def test_history_json_parity_between_slim_v2_and_full_views():
    sid = await insert_strategy()
    day = DATES[-1]
    async with async_session() as db:
        from app.models.strategy import Strategy

        spec = StrategySpec.from_row(await db.get(Strategy, sid))
        members = await resolve_pool(db, spec)

    ev = evaluate(spec, members, FakeMarketData(_until(day)), trigger="manual", now=_moment(day))
    full_views = committed_views(ev, slim_historical=False)
    slim_views = committed_views(ev, slim_historical=True)

    assert len(full_views) > 10
    assert all(v.get("v") == 2 for v in slim_views[:-1])
    assert "v" not in slim_views[-1] and slim_views[-1] == full_views[-1]
    # Latest day retains explicit None keys for frontend `!== null` order checks.
    assert any(r["order_status"] is None for r in slim_views[-1]["rows"])
    assert all("order_status" in r for r in slim_views[-1]["rows"])

    # Slimming is idempotent.
    assert slim_day_view(slim_views[0]) == slim_views[0]

    # Byte-for-byte identical /history response JSON between full views and slimmed compressed blobs.
    raw_full_blobs = [dumps_compressed_json(v) for v in full_views]
    raw_slim_blobs = [dumps_compressed_json(v) for v in slim_views]
    assert history_json(sid, raw_slim_blobs) == history_json(sid, raw_full_blobs)
    assert build_history_view(sid, slim_views) == build_history_view(sid, full_views)
    # Also verify significant compression savings.
    assert sum(len(b) for b in raw_slim_blobs) < sum(len(json.dumps(v).encode()) for v in full_views) * 0.2


async def test_stored_columns_are_written_as_zlib_blobs_and_wal_pragma_is_set():
    async with engine.connect() as conn:
        limit = (await conn.exec_driver_sql("PRAGMA journal_size_limit")).scalar()
    assert limit == 4_194_304

    sid = await insert_strategy()
    await _runner(FakeMarketData(_until(DATES[-1])), _moment(DATES[-1])).run(sid, "manual")

    async with async_session() as db:
        types = (
            await db.execute(
                text('SELECT typeof(state), typeof("view") FROM strategy_days WHERE strategy_id = :sid'),
                {"sid": sid},
            )
        ).all()
        assert types and all(st == "blob" and vw == "blob" for st, vw in types)
        run_types = (
            await db.execute(text("SELECT typeof(result) FROM strategy_runs WHERE strategy_id = :sid"), {"sid": sid})
        ).scalars().all()
        assert run_types == ["blob"]
        raw_views = await list_day_views_raw(db, sid)
        assert raw_views and all(isinstance(v, bytes) for v in raw_views)


# --------------------------------------------------------------------------- advance & commit guard


async def test_advance_clears_previous_latest_state_and_slims_its_view():
    sid = await insert_strategy()
    day1, day2 = DATES[-2], DATES[-1]
    await _runner(FakeMarketData(_until(day1)), _moment(day1)).run(sid, "manual")
    days1 = await _stored_days(sid)
    assert all(d.state == {} and d.view.get("v") == 2 for d in days1[:-1])
    assert days1[-1].state.get("version") == 1 and "v" not in days1[-1].view
    prev_id = days1[-1].id

    await _runner(FakeMarketData(_until(day2)), _moment(day2)).run(sid, "manual")
    days2 = await _stored_days(sid)
    assert len(days2) == len(days1) + 1
    prev_now = next(d for d in days2 if d.id == prev_id)
    assert prev_now.state == {}, "previous latest_day state must be cleared once newer day commits"
    assert prev_now.view.get("v") == 2, "previous latest_day view must be slimmed once newer day commits"
    assert days2[-1].state.get("version") == 1 and "v" not in days2[-1].view


async def test_aborted_commit_on_checkpoint_change_preserves_previous_latest_state_and_view():
    sid = await insert_strategy()
    day1, day2 = DATES[-2], DATES[-1]
    await _runner(FakeMarketData(_until(day1)), _moment(day1)).run(sid, "manual")
    before = (await _stored_days(sid))[-1]
    assert before.state.get("version") == 1 and "v" not in before.view

    db_path = os.environ["DATABASE_URL"].split("///", 1)[1]

    class Editing(FakeMarketData):
        def daily(self, codes, min_bars, markets):
            with sqlite3.connect(db_path) as conn:
                conn.execute("UPDATE strategies SET slippage_rate = 0.002 WHERE id = ?", (sid,))
            return super().daily(codes, min_bars, markets)

    run_id = await _runner(Editing(_until(day2)), _moment(day2)).run(sid, "manual")
    async with async_session() as db:
        run = await db.get(StrategyRun, run_id)
    assert run.status == "error" and "被修改" in run.error

    after = (await _stored_days(sid))[-1]
    assert after.id == before.id
    assert after.state == before.state and after.state.get("version") == 1
    assert after.view == before.view and "v" not in after.view


# --------------------------------------------------------------------------- StrategyRun.headline & pruning


async def test_run_headline_and_pruning_spares_newest_and_latest_manual_served():
    sid = await insert_strategy()
    other_sid = await insert_strategy(name="Other")
    small_keep = get_settings().model_copy(update={"strategy_runs_keep_per_strategy": 3})

    # Seed an older manual served run (id will be oldest) + several scheduled runs, plus a run on another strategy.
    async with async_session() as db:
        manual_old = StrategyRun(
            strategy_id=sid,
            trigger="manual",
            served_request_at=at(8, 0),
            started_at=at(8, 1),
            status="ok",
            headline="old manual served",
            result={"headline": "old manual served", "tag": "manual_old"},
        )
        manual_unserved = StrategyRun(
            strategy_id=sid,
            trigger="manual",
            served_request_at=None,
            started_at=at(8, 2),
            status="ok",
            headline="old manual unserved",
            result={"headline": "old manual unserved"},
        )
        other_run = StrategyRun(
            strategy_id=other_sid,
            trigger="schedule",
            started_at=at(8, 3),
            status="ok",
            headline="other strategy",
            result={"headline": "other strategy"},
        )
        db.add_all([manual_old, manual_unserved, other_run])
        for i in range(4):
            db.add(
                StrategyRun(
                    strategy_id=sid,
                    trigger="schedule",
                    started_at=at(9, i),
                    status="ok",
                    headline=f"sched-{i}",
                    result={"headline": f"sched-{i}"},
                )
            )
        await db.commit()
        manual_old_id = manual_old.id
        other_run_id = other_run.id

    # Trigger one scheduled run through StrategyRunner -> commits new run and prunes to keep=3 + latest manual served.
    run_id = await _runner(FakeMarketData(_until(DATES[-1])), _moment(DATES[-1]), settings=small_keep).run(
        sid, "schedule"
    )
    assert run_id is not None

    async with async_session() as db:
        listed = await list_runs(db, sid, limit=50)
        remaining_ids = [r.id for r, _ in listed]
        # 3 newest runs + spared manual_old_id = 4 rows; older unserved manual & oldest scheduled runs deleted.
        assert len(remaining_ids) == 4
        assert run_id == remaining_ids[0]
        assert manual_old_id in remaining_ids
        # list_runs returns headline without loading result.
        assert all("result" in inspect(r).unloaded for r, _ in listed)
        assert listed[0][1] is not None and "净值" in listed[0][1]
        # Other strategy's runs untouched.
        assert await db.get(StrategyRun, other_run_id) is not None

    # get_run in a fresh session returns full decoded result.
    async with async_session() as db:
        full = await crud_get_run(db, sid, run_id)
        assert full is not None and full.result["headline"] == full.headline and len(full.result["codes"]) == len(CODES)


# --------------------------------------------------------------------------- scripts/compact_strategy_db.py


async def test_compact_strategy_db_migrates_legacy_db_and_preserves_all_reads(tmp_path):
    # Compute real evaluation days to populate a standalone legacy-format SQLite DB.
    sid = await insert_strategy(name="LegacyStrat")
    day1, day2 = DATES[-2], DATES[-1]
    async with async_session() as db:
        from app.models.strategy import Strategy

        row = await db.get(Strategy, sid)
        spec = StrategySpec.from_row(row)
        members = await resolve_pool(db, spec)

    ev = evaluate(spec, members, FakeMarketData(_until(day1)), trigger="manual", now=_moment(day1))
    full_views = committed_views(ev, slim_historical=False)
    expected_history_bytes = history_json(sid, full_views)

    from app.services.strategy.presentation import build_run_result
    from app.services.strategy.runtime import book_to_json

    run_result = build_run_result(ev)
    expected_headline = run_result["headline"]

    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_db)
    conn.execute("PRAGMA journal_mode=WAL")
    # Legacy schema: NO strategy_runs.headline column, JSON TEXT columns for state/view/result.
    conn.executescript(
        """
        CREATE TABLE scheduled_jobs (id INTEGER PRIMARY KEY);
        CREATE TABLE instruments (id INTEGER PRIMARY KEY);
        CREATE TABLE strategies (id INTEGER PRIMARY KEY, name VARCHAR(255));
        CREATE TABLE strategy_pools (id INTEGER PRIMARY KEY);
        CREATE TABLE ai_settings (id INTEGER PRIMARY KEY);
        CREATE TABLE alerts (id INTEGER PRIMARY KEY, created_at DATETIME, read_at DATETIME);
        CREATE TABLE strategy_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id INTEGER NOT NULL,
            "trigger" VARCHAR(16) NOT NULL,
            served_request_at DATETIME,
            started_at DATETIME NOT NULL,
            finished_at DATETIME,
            duration_ms INTEGER,
            status VARCHAR(16) NOT NULL,
            error TEXT,
            as_of DATE,
            signal_basis VARCHAR(16),
            late BOOLEAN NOT NULL DEFAULT 0,
            outcome VARCHAR(16),
            portfolio_value FLOAT,
            nav FLOAT,
            cash FLOAT,
            target_cash_weight FLOAT,
            actual_cash_weight FLOAT,
            order_count INTEGER,
            alert_status VARCHAR(16) NOT NULL DEFAULT 'not_requested',
            alert_channels JSON NOT NULL DEFAULT '{}',
            result JSON,
            run_kind VARCHAR(16),
            days_committed INTEGER,
            committed_through DATE
        );
        CREATE TABLE strategy_days (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id INTEGER NOT NULL,
            date DATE NOT NULL,
            book_key VARCHAR(64) NOT NULL,
            synthesized BOOLEAN NOT NULL DEFAULT 0,
            nav FLOAT NOT NULL,
            portfolio_value FLOAT NOT NULL,
            cash FLOAT NOT NULL,
            state JSON NOT NULL,
            "view" JSON NOT NULL,
            run_id INTEGER,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
            UNIQUE (strategy_id, date)
        );
        """
    )
    conn.execute("INSERT INTO strategies (id, name) VALUES (?, ?)", (sid, "LegacyStrat"))
    # Insert 5 legacy runs (1 manual served oldest + 4 scheduled) with uncompressed JSON text.
    legacy_result_text = json.dumps(run_result)  # default ensure_ascii=True, space-padded
    conn.execute(
        'INSERT INTO strategy_runs (strategy_id, "trigger", served_request_at, started_at, status, result) '
        "VALUES (?, 'manual', ?, ?, 'ok', ?)",
        (sid, at(8, 0).isoformat(), at(8, 1).isoformat(), legacy_result_text),
    )
    for i in range(4):
        conn.execute(
            'INSERT INTO strategy_runs (strategy_id, "trigger", started_at, status, result) '
            "VALUES (?, 'schedule', ?, 'ok', ?)",
            (sid, (at(9, 0) + timedelta(minutes=i)).isoformat(), legacy_result_text),
        )
    for day_obj, view_obj, refs in zip(ev.result.days, full_views, ev.refs, strict=False):
        state_text = json.dumps(book_to_json(day_obj.book, members=ev.members, refs=refs))
        view_text = json.dumps(view_obj)
        conn.execute(
            'INSERT INTO strategy_days (strategy_id, date, book_key, synthesized, nav, portfolio_value, cash, state, "view", run_id) '
            "VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, 1)",
            (sid, day_obj.date.date().isoformat(), ev.book_key, day_obj.nav, day_obj.portfolio_value, day_obj.cash,
             state_text, view_text),
        )
    conn.commit()
    conn.close()

    before_size = os.path.getsize(legacy_db)

    # Dry-run reports changes without modifying the file or schema.
    dry = compact_strategy_db(str(legacy_db), dry_run=True, keep_runs=2)
    assert dry.dry_run is True
    assert dry.days_updated == len(full_views)
    assert dry.runs_updated == 5
    assert dry.runs_pruned == 2  # 5 runs -> keep 2 newest + 1 oldest manual served = 3 kept, 2 pruned
    assert os.path.getsize(legacy_db) == before_size

    # Real compaction migrates schema, slims/compresses, prunes runs, checkpoints WAL, and VACUUMs.
    done = compact_strategy_db(str(legacy_db), dry_run=False, keep_runs=2)
    assert done.days_updated == len(full_views)
    assert done.runs_pruned == 2
    assert done.bytes_after < before_size * 0.35
    assert done.wal_bytes_after == 0

    # Second run is a no-op (idempotent).
    again = compact_strategy_db(str(legacy_db), dry_run=False, keep_runs=2)
    assert again.days_updated == 0 and again.runs_updated == 0 and again.runs_pruned == 0

    # Verify compacted DB works for /history, advance(), list_runs, and get_run!
    verify = sqlite3.connect(legacy_db)
    try:
        raw_days = verify.execute(
            'SELECT id, date, book_key, state, "view" FROM strategy_days WHERE strategy_id = ? ORDER BY date',
            (sid,),
        ).fetchall()
        assert len(raw_days) == len(full_views)
        assert all(isinstance(st, bytes) and isinstance(vw, bytes) for _, _, _, st, vw in raw_days)
        assert all(loads_compressed_json(st) == {} for _, _, _, st, _ in raw_days[:-1])
        assert all(loads_compressed_json(vw).get("v") == 2 for _, _, _, _, vw in raw_days[:-1])

        # /history output is byte-for-byte identical to the original legacy DB!
        assert history_json(sid, [vw for _, _, _, _, vw in raw_days]) == expected_history_bytes

        # Latest day's state can resume via stored_book() + evaluate() (advance to day2).
        last_id, last_date, last_key, last_state, last_view = raw_days[-1]

        class _Row:
            id = last_id
            date = date.fromisoformat(last_date)
            book_key = last_key
            state = loads_compressed_json(last_state)
            view = loads_compressed_json(last_view)

        resumed = stored_book(_Row)
        ev2 = evaluate(spec, members, FakeMarketData(_until(day2)), trigger="manual", now=_moment(day2), stored=resumed)
        assert ev2.status == "ok" and ev2.kind == "advance" and ev2.committed == 1 and ev2.as_of == day2

        # strategy_runs has headline backfilled, compressed result intact, and oldest manual served spared.
        runs_after = verify.execute(
            'SELECT id, "trigger", served_request_at, headline, result FROM strategy_runs ORDER BY id'
        ).fetchall()
        assert len(runs_after) == 3
        assert runs_after[0][1] == "manual" and runs_after[0][2] is not None
        assert all(hl == expected_headline for _, _, _, hl, _ in runs_after)
        assert all(isinstance(res, bytes) and loads_compressed_json(res) == run_result for _, _, _, _, res in runs_after)
    finally:
        verify.close()


def test_compact_strategy_db_dry_run_is_zero_touch_on_wal_db(tmp_path):
    """--dry-run opens SQLite in read-only URI mode and leaves DB + uncheckpointed WAL byte-unchanged."""
    src_db = tmp_path / "src.db"
    src_wal = Path(f"{src_db}-wal")
    src_shm = Path(f"{src_db}-shm")

    writer = sqlite3.connect(src_db)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.executescript(
        """
        CREATE TABLE strategy_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id INTEGER NOT NULL,
            "trigger" VARCHAR(16) NOT NULL,
            served_request_at DATETIME,
            started_at DATETIME NOT NULL,
            status VARCHAR(16) NOT NULL,
            result JSON
        );
        CREATE TABLE strategy_days (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id INTEGER NOT NULL,
            date DATE NOT NULL,
            book_key VARCHAR(64) NOT NULL,
            synthesized BOOLEAN NOT NULL DEFAULT 0,
            nav FLOAT NOT NULL,
            portfolio_value FLOAT NOT NULL,
            cash FLOAT NOT NULL,
            state JSON NOT NULL,
            "view" JSON NOT NULL,
            run_id INTEGER
        );
        """
    )
    writer.commit()

    # Hold a read snapshot so closing the writer does not checkpoint the WAL.
    holder = sqlite3.connect(src_db)
    holder.execute("BEGIN")
    holder.execute("SELECT COUNT(*) FROM strategy_days").fetchall()

    sample_view = {
        "date": "2026-10-13",
        "nav": 1.01,
        "portfolio_value": 101000.0,
        "cash": 1000.0,
        "target_cash_weight": 0.0,
        "actual_cash_weight": 0.01,
        "roles": ["primary"],
        "rows": [{"code": "510300", "type": "etf", "name": "沪深300", "shares": 100, "held": True, "order_status": None}],
        "trades": [],
        "headline": "2026-10-13 · 净值 1.0100",
        "notes": ["note"],
    }
    for i in range(10):
        day_str = f"2026-10-{10 + i:02d}"
        v = {**sample_view, "date": day_str}
        writer.execute(
            'INSERT INTO strategy_days (strategy_id, date, book_key, nav, portfolio_value, cash, state, "view") '
            "VALUES (1, ?, 'k', 1.01, 101000.0, 1000.0, ?, ?)",
            (day_str, json.dumps({"version": 1, "date": day_str}), json.dumps(v)),
        )
    writer.execute(
        'INSERT INTO strategy_runs (strategy_id, "trigger", started_at, status, result) '
        "VALUES (1, 'schedule', '2026-10-19T07:30:00', 'ok', ?)",
        (json.dumps({"headline": "h-wal", "codes": sample_view["rows"]}),),
    )
    writer.commit()
    writer.close()

    # Copy DB + uncheckpointed WAL + SHM to a standalone path with no active connections
    # (the exact condition where RW connect + close would auto-checkpoint & delete the WAL).
    target_db = tmp_path / "target.db"
    target_wal = Path(f"{target_db}-wal")
    target_shm = Path(f"{target_db}-shm")
    target_db.write_bytes(src_db.read_bytes())
    target_wal.write_bytes(src_wal.read_bytes())
    target_shm.write_bytes(src_shm.read_bytes())
    holder.close()

    assert target_wal.stat().st_size > 0
    db_sha_before = hashlib.sha256(target_db.read_bytes()).hexdigest()
    wal_sha_before = hashlib.sha256(target_wal.read_bytes()).hexdigest()

    report = compact_strategy_db(str(target_db), dry_run=True)

    assert report.dry_run is True
    assert report.days_total == 10 and report.days_updated == 10
    assert report.runs_total == 1 and report.runs_updated == 1
    assert report.bytes_before == report.bytes_after
    assert report.wal_bytes_before == report.wal_bytes_after > 0
    assert target_wal.exists()
    assert hashlib.sha256(target_db.read_bytes()).hexdigest() == db_sha_before
    assert hashlib.sha256(target_wal.read_bytes()).hexdigest() == wal_sha_before


# --------------------------------------------------------------------------- T-08 regression tests


async def test_prune_failure_after_commit_still_dispatches_alert_and_completes_run(monkeypatch):
    """A failure during post-dispatch run pruning must never block alert dispatch or leave alert_status=dispatching."""
    from app.scheduler import strategies as strategies_module
    from app.services.scheduler.channels import bootstrap_channels, channel_registry

    bootstrap_channels()
    sent: list[dict] = []

    class _ProbeChannel:
        name = "test-t09-probe"

        async def send(self, payload, ctx):
            sent.append(payload)

    channel_registry._channels[_ProbeChannel.name] = _ProbeChannel()
    try:
        sid = await insert_strategy(alert_enabled=True, channels=[_ProbeChannel.name])

        async def exploding_prune(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(strategies_module, "_prune_old_runs", exploding_prune)
        run_id = await _runner(FakeMarketData(_until(DATES[-1])), _moment(DATES[-1])).run(sid, "schedule")
        assert run_id is not None
        assert len(sent) == 1
        async with async_session() as db:
            run = await db.get(StrategyRun, run_id)
        assert run is not None and run.status == "ok"
        assert run.alert_status == "sent" and run.alert_channels == {_ProbeChannel.name: "ok"}
    finally:
        channel_registry._channels.pop(_ProbeChannel.name, None)


async def test_synthesized_flag_preserved_for_non_last_batch_day(monkeypatch):
    """StrategyDay.synthesized must be read from the full view before slim_day_view drops the key."""
    from app.scheduler import strategies as strategies_module
    from app.services.strategy.presentation import committed_views as real_committed_views

    sid = await insert_strategy()

    def marked_views(ev, *, slim_historical=False):
        views = real_committed_views(ev, slim_historical=slim_historical)
        assert slim_historical is False
        # Mark an earlier batch day as synthesized to prove non-last rows preserve the flag.
        if len(views) >= 2:
            views[-2] = {**views[-2], "synthesized": True}
        return views

    monkeypatch.setattr(strategies_module, "committed_views", marked_views)
    await _runner(FakeMarketData(_until(DATES[-1])), _moment(DATES[-1])).run(sid, "manual")
    days = await _stored_days(sid)
    assert len(days) >= 2
    assert days[-2].synthesized is True
    assert days[-2].view.get("v") == 2 and "synthesized" not in days[-2].view


def test_stored_book_raises_clear_error_on_empty_pruned_state():
    from types import SimpleNamespace

    from app.services.strategy.runtime import StrategyRunError

    pruned_row = SimpleNamespace(
        id=42,
        date=DATES[-1],
        book_key="k",
        state={},
        view={"v": 2, "date": DATES[-1].isoformat(), "rows": []},
    )
    with pytest.raises(StrategyRunError, match="已被裁剪"):
        stored_book(pruned_row)


def test_slim_day_view_preserves_explicit_none_weight_and_shares():
    """Explicit None for shares/actual_weight/target_weight/booleans must round-trip as None, not 0/False."""
    full_view = {
        "date": "2026-10-12",
        "signal_basis": "close",
        "synthesized": False,
        "cutoff": None,
        "late": False,
        "today": None,
        "roles": ["primary"],
        "outcome": "cash",
        "nav": 1.0,
        "portfolio_value": 0.0,
        "cash": 0.0,
        "daily_return": 0.0,
        "return_since_start": 0.0,
        "target_cash_weight": 1.0,
        "actual_cash_weight": 1.0,
        "target": {"members": [], "weights": {}, "cash_weight": 1.0},
        "rows": [
            {
                "code": "510300",
                "type": "etf",
                "name": "沪深300",
                "shares": None,
                "actual_weight": None,
                "target_weight": None,
                "score": None,
                "rank": None,
                "eligible": False,
                "target": False,
                "protected": False,
                "held": False,
                "average_cost": None,
                "primary_raw": None,
                "primary_gate": "unavailable",
                "order_status": None,
            },
            {
                "code": "510500",
                "type": "etf",
                "name": "中证500",
                "shares": 0,
                "actual_weight": 0.0,
                "target_weight": 0.0,
                "score": 0.5,
                "rank": 1,
                "eligible": True,
                "target": False,
                "protected": False,
                "held": False,
                "average_cost": None,
                "primary_raw": 0.5,
                "primary_gate": "pass",
                "order_status": None,
            },
        ],
        "cash_rows": [],
        "orders": [],
        "orders_estimated": False,
        "trades": [],
        "headline": "2026-10-12 · 目标空仓 · 净值 1.0000",
        "notes": ["note1", "note2"],
        "late_start": [],
        "adjustments": [],
    }
    latest_view = {
        **full_view,
        "date": "2026-10-13",
        "rows": [{**r, "shares": 0} for r in full_view["rows"]],
    }
    slim = slim_day_view(full_view)

    # Non-null zero defaults are still omitted on 510500, while explicit None is kept on 510300.
    row_510300 = next(r for r in slim["rows"] if r["code"] == "510300")
    row_510500 = next(r for r in slim["rows"] if r["code"] == "510500")
    assert row_510300["actual_weight"] is None and row_510300["target_weight"] is None and row_510300["shares"] is None
    assert "shares" not in row_510500 and "actual_weight" not in row_510500 and "target_weight" not in row_510500

    hist_slim = build_history_view(1, [slim, latest_view])
    hist_full = build_history_view(1, [full_view, latest_view])
    assert hist_slim == hist_full
    assert hist_slim["series"]["510300"]["shares"][0] is None
    assert hist_slim["series"]["510300"]["actual_weight"][0] is None
    assert hist_slim["series"]["510300"]["target_weight"][0] is None
    assert history_json(1, [dumps_compressed_json(slim), dumps_compressed_json(latest_view)]) == history_json(
        1, [dumps_compressed_json(full_view), dumps_compressed_json(latest_view)]
    )


def test_compact_strategy_db_no_vacuum_minimal_tables_and_latest_guard(tmp_path):
    """Compaction handles minimal tables (no alerts/etc.), --no-vacuum, batching, and never clobbers latest day."""
    db_path = tmp_path / "minimal.db"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    # Minimal schema: ONLY strategy_days and strategy_runs (no alerts/strategies/scheduled_jobs tables).
    conn.executescript(
        """
        CREATE TABLE strategy_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id INTEGER NOT NULL,
            "trigger" VARCHAR(16) NOT NULL,
            served_request_at DATETIME,
            started_at DATETIME NOT NULL,
            status VARCHAR(16) NOT NULL,
            result JSON
        );
        CREATE TABLE strategy_days (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id INTEGER NOT NULL,
            date DATE NOT NULL,
            book_key VARCHAR(64) NOT NULL,
            synthesized BOOLEAN NOT NULL DEFAULT 0,
            nav FLOAT NOT NULL,
            portfolio_value FLOAT NOT NULL,
            cash FLOAT NOT NULL,
            state JSON NOT NULL,
            "view" JSON NOT NULL,
            run_id INTEGER,
            UNIQUE (strategy_id, date)
        );
        """
    )
    sample_view = {
        "date": "2026-10-10",
        "signal_basis": "close",
        "synthesized": False,
        "nav": 1.0,
        "portfolio_value": 100000.0,
        "cash": 100000.0,
        "target_cash_weight": 1.0,
        "actual_cash_weight": 1.0,
        "roles": ["primary"],
        "rows": [{"code": "510300", "type": "etf", "name": "沪深300", "shares": 0, "order_status": None}],
        "trades": [],
        "headline": "h",
        "notes": ["n1", "n2"],
    }
    for i in range(7):
        day_str = f"2026-10-{10 + i:02d}"
        v = {**sample_view, "date": day_str}
        st = {"version": 1, "date": day_str, "codes": ["510300"]}
        conn.execute(
            'INSERT INTO strategy_days (strategy_id, date, book_key, nav, portfolio_value, cash, state, "view") '
            "VALUES (1, ?, 'k', 1.0, 100000.0, 100000.0, ?, ?)",
            (day_str, json.dumps(st), json.dumps(v)),
        )
    conn.execute(
        'INSERT INTO strategy_runs (strategy_id, "trigger", started_at, status, result) '
        "VALUES (1, 'schedule', '2026-10-16T07:30:00', 'ok', ?)",
        (json.dumps({"headline": "h-min"}),),
    )
    conn.commit()
    conn.close()

    # Run with small batch_size=2 and vacuum=False (--no-vacuum).
    report = compact_strategy_db(str(db_path), dry_run=False, vacuum=False, batch_size=2)
    assert report.vacuumed is False
    assert report.days_total == 7 and report.days_updated == 7
    assert report.runs_total == 1 and report.runs_updated == 1

    # Verify latest day retained full state & view, earlier days were pruned/slimmed, and headline was added.
    verify = sqlite3.connect(db_path)
    try:
        rows = verify.execute('SELECT date, state, "view" FROM strategy_days ORDER BY date').fetchall()
        assert len(rows) == 7
        assert all(loads_compressed_json(st) == {} and loads_compressed_json(vw).get("v") == 2 for _, st, vw in rows[:-1])
        last_date, last_st, last_vw = rows[-1]
        assert last_date == "2026-10-16"
        assert loads_compressed_json(last_st)["date"] == "2026-10-16"
        assert "v" not in loads_compressed_json(last_vw)

        # Verify the SQL guard `date < (SELECT MAX(date) ...)` itself refuses to clobber the latest day.
        cur = verify.execute(
            'UPDATE strategy_days SET state = ?, "view" = ? '
            "WHERE date = '2026-10-16' AND date < ("
            "SELECT MAX(d2.date) FROM strategy_days d2 WHERE d2.strategy_id = strategy_days.strategy_id"
            ")",
            (dumps_compressed_json({}), dumps_compressed_json({"v": 2})),
        )
        assert cur.rowcount == 0
        verify.commit()

        hl = verify.execute("SELECT headline FROM strategy_runs").fetchone()[0]
        assert hl == "h-min"
    finally:
        verify.close()
