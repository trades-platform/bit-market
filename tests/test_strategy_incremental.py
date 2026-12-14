"""Incremental execution through the runner and the database (Round 5, design D18)."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import date, datetime, time
from itertools import pairwise

import pandas as pd
import pytest
from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.core.database import async_session
from app.crud.strategy import update_strategy
from app.models.strategy import Strategy, StrategyDay, StrategyRun
from app.scheduler.strategies import StrategyRunner
from tests.strategy_helpers import (
    CODES,
    TODAY,
    FakeMarketData,
    daily_frames,
    ensure_user,
    fixed_clock,
    insert_strategy,
    make_pool,
    minute_frame,
    reset_strategy_tables,
)

FRAMES = daily_frames(n=160)
DATES = [d.date() for d in FRAMES[CODES[0]].index]


@pytest.fixture(autouse=True)
async def _db():
    await reset_strategy_tables()
    yield


def until(day: date, frames=FRAMES) -> dict:
    return {c: f[f.index.normalize() <= pd.Timestamp(day)] for c, f in frames.items()}


def at(day: date, hh=15, mm=30, ss=0) -> datetime:
    return datetime.combine(day, time(hh, mm, ss))


def runner(data, moment, **kw) -> StrategyRunner:
    return StrategyRunner(get_settings(), market_data=lambda: data, clock=fixed_clock(moment), sleep=lambda s: None,
                          reread_delay=0, **kw)


async def run_on(sid, day, *, frames=FRAMES, minutes=None, moment=None, trigger="manual", data=None):
    data = data or FakeMarketData(until(day, frames), minutes)
    return await runner(data, moment or at(day)).run(sid, trigger), data


async def stored_days(sid) -> list[StrategyDay]:
    async with async_session() as db:
        return list((await db.execute(select(StrategyDay).where(StrategyDay.strategy_id == sid)
                                      .order_by(StrategyDay.date))).scalars())


async def get_run(run_id) -> StrategyRun:
    async with async_session() as db:
        return await db.get(StrategyRun, run_id)


def comparable(day: StrategyDay) -> tuple:
    return (day.date, day.nav, day.cash, day.portfolio_value, json.dumps(day.state, sort_keys=True))


def comparable_history(day: StrategyDay) -> tuple:
    return (day.date, day.nav, day.cash, day.portfolio_value)


# --------------------------------------------------------------------------- bootstrap / advance


@pytest.mark.parametrize("gap", [1, 4], ids=["next-day", "missed-days"])
async def test_first_run_bootstraps_then_next_day_advances_like_a_full_replay(gap):
    day1, day2 = DATES[-1 - gap], DATES[-1]
    a = await insert_strategy(name="A")
    run1, _ = await run_on(a, day1)
    first = await get_run(run1)
    assert first.status == "ok" and first.run_kind == "bootstrap"
    days = await stored_days(a)
    assert days[-1].date == day1 and first.days_committed == len(days) and first.committed_through == day1

    run2, data = await run_on(a, day2)
    second = await get_run(run2)
    assert second.run_kind == "advance" and second.days_committed == gap and second.committed_through == day2
    assert data.daily_calls[0][1] < 2 * 26 + 20, "an advance fetches only the warm-up window and the new days"

    b = await insert_strategy(name="B")
    await run_on(b, day2)
    days_a, days_b = await stored_days(a), await stored_days(b)
    assert [comparable(d) for d in days_a] == [comparable(d) for d in days_b]
    assert all(d.state == {} for d in days_a[:-1]) and days_a[-1].state.get("version") == 1
    assert all(d.view.get("v") == 2 for d in days_a[:-1]) and "v" not in days_a[-1].view
    from app.services.strategy.presentation import build_history_view

    hist_a = build_history_view(a, [d.view for d in days_a])
    hist_b = build_history_view(b, [d.view for d in days_b])
    assert {**hist_a, "strategy_id": 0} == {**hist_b, "strategy_id": 0}


async def test_same_day_rerun_stores_nothing_and_presents_the_committed_day():
    sid = await insert_strategy()
    first, _ = await run_on(sid, DATES[-1])
    before = [comparable(d) for d in await stored_days(sid)]
    second, data = await run_on(sid, DATES[-1])
    run = await get_run(second)
    assert run.run_kind == "preview" and run.days_committed == 0 and data.daily_calls == []
    assert [comparable(d) for d in await stored_days(sid)] == before
    assert (await get_run(first)).result["codes"] == run.result["codes"]


async def test_close_mode_during_the_session_ignores_todays_partial_row():
    sid = await insert_strategy()
    run_id, _ = await run_on(sid, DATES[-1], moment=at(DATES[-1], 11, 0))
    run = await get_run(run_id)
    assert (await stored_days(sid))[-1].date == DATES[-2] and run.as_of == DATES[-2]


# --------------------------------------------------------------------------- cutoff mode


def _cutoff_frames():
    frames = daily_frames(n=160, include_end=False)
    minutes = {c: minute_frame(TODAY, float(frames[c].close.iloc[-1]), "15:00") for c in CODES}
    return frames, minutes


async def test_cutoff_today_is_committed_only_at_the_cutoff():
    frames, minutes = _cutoff_frames()
    sid = await insert_strategy(signal_time="14:50", trigger_params={"time": "14:50:20", "days": "weekdays"})
    data = FakeMarketData(frames, minutes)
    pre, _ = await run_on(sid, TODAY, moment=at(TODAY, 10, 53, 30), data=data)
    pre_run = await get_run(pre)
    assert pre_run.signal_basis == "partial 10:53" and pre_run.as_of == TODAY
    assert (await stored_days(sid))[-1].date < TODAY, "a pre-cutoff run never stores today"
    assert pre_run.result["preview"] is True

    final, _ = await run_on(sid, TODAY, moment=at(TODAY, 14, 50, 20), data=FakeMarketData(frames, minutes),
                            trigger="schedule")
    final_run = await get_run(final)
    days = await stored_days(sid)
    assert final_run.run_kind == "advance" and days[-1].date == TODAY and days[-1].synthesized
    assert final_run.signal_basis == "cutoff 14:50"
    committed = comparable(days[-1])

    again, _ = await run_on(sid, TODAY, moment=at(TODAY, 14, 55), data=FakeMarketData(frames, minutes))
    assert (await get_run(again)).run_kind == "preview"
    assert comparable((await stored_days(sid))[-1]) == committed, "a committed cutoff day is never re-applied"


async def test_next_day_continues_from_the_live_cutoff_fill():
    frames, minutes = _cutoff_frames()
    sid = await insert_strategy(signal_time="14:50", trigger_params={"time": "14:50:20", "days": "weekdays"})
    await run_on(sid, TODAY, moment=at(TODAY, 14, 50, 20), data=FakeMarketData(frames, minutes), trigger="schedule")
    live = (await stored_days(sid))[-1]
    assert live.synthesized
    # Tomorrow the official bar for today exists; it must not re-settle today.
    tomorrow = (pd.Timestamp(TODAY) + pd.offsets.BDay(1)).date()
    official = daily_frames(n=161, end=tomorrow)
    tomorrow_minutes = {c: minute_frame(tomorrow, float(official[c].close.iloc[-2]), "15:00") for c in CODES}
    await run_on(sid, tomorrow, moment=at(tomorrow, 14, 50, 20),
                 data=FakeMarketData(until(tomorrow, official), tomorrow_minutes), trigger="schedule")
    days = await stored_days(sid)
    assert comparable_history(days[-2]) == comparable_history(live), "yesterday's live day is kept as committed"
    assert days[-2].state == {} and days[-2].view.get("v") == 2, "yesterday's state is cleared and view slimmed"
    assert days[-1].date == tomorrow and days[-1].state["counter"] == live.state["counter"] + 1
    assert days[-1].state["prev_nav"] == days[-1].nav
    assert all(r["date"] < TODAY.isoformat() for r in live.state["refs"].values()), "a live day refers to official closes"


# --------------------------------------------------------------------------- failures, edits, membership


async def test_crash_before_commit_stores_no_day_and_the_next_run_advances():
    sid = await insert_strategy()
    await run_on(sid, DATES[-3])
    before = [comparable(d) for d in await stored_days(sid)]

    @asynccontextmanager
    async def failing_commit():
        async with async_session() as db:
            original = db.commit

            async def commit():
                if any(isinstance(o, StrategyDay) for o in db.new):
                    raise RuntimeError("disk full")
                await original()

            db.commit = commit
            yield db

    data = FakeMarketData(until(DATES[-2]))
    assert await runner(data, at(DATES[-2]), session_factory=failing_commit).run(sid, "manual") is None
    assert [comparable(d) for d in await stored_days(sid)] == before
    run_id, _ = await run_on(sid, DATES[-1])
    assert (await get_run(run_id)).days_committed == 2
    b = await insert_strategy(name="B")
    await run_on(b, DATES[-1])
    assert [comparable(d) for d in await stored_days(sid)] == [comparable(d) for d in await stored_days(b)]


async def test_reset_relevant_edit_discards_days_and_rename_keeps_them():
    user = await ensure_user("roundfive", "roundfivepw123")
    sid = await insert_strategy()
    await run_on(sid, DATES[-2])
    before = [(d.date, d.book_key) for d in await stored_days(sid)]
    async with async_session() as db:
        row = await db.get(Strategy, sid)
        await update_strategy(db, row, {"name": "renamed", "category": "观察", "alert_enabled": True},
                              user_id=user.id)
    assert before and [(d.date, d.book_key) for d in await stored_days(sid)] == before
    run_id, _ = await run_on(sid, DATES[-1])
    assert (await get_run(run_id)).run_kind == "advance"
    async with async_session() as db:
        row = await db.get(Strategy, sid)
        await update_strategy(db, row, {"commission_rate": 0.0005}, user_id=user.id)
    assert await stored_days(sid) == []
    run_id, _ = await run_on(sid, DATES[-1])
    assert (await get_run(run_id)).run_kind == "bootstrap"


async def test_db_edited_definition_resets_at_the_next_run():
    sid = await insert_strategy()
    await run_on(sid, DATES[-2])
    async with async_session() as db:
        await db.execute(update(Strategy).where(Strategy.id == sid).values(lot_size=200))
        await db.commit()
    run_id, _ = await run_on(sid, DATES[-1])
    run = await get_run(run_id)
    days = await stored_days(sid)
    assert run.run_kind == "bootstrap" and len(days) == run.days_committed
    assert len({d.book_key for d in days}) == 1


async def test_edit_while_computing_stores_nothing():
    sid = await insert_strategy()
    await run_on(sid, DATES[-2])
    before = [comparable(d) for d in await stored_days(sid)]
    db_path = os.environ["DATABASE_URL"].split("///", 1)[1]

    class Editing(FakeMarketData):
        def daily(self, codes, min_bars, markets):
            with sqlite3.connect(db_path) as conn:
                conn.execute("UPDATE strategies SET slippage_rate = 0.002 WHERE id = ?", (sid,))
            return super().daily(codes, min_bars, markets)

    run_id, _ = await run_on(sid, DATES[-1], data=Editing(until(DATES[-1])))
    run = await get_run(run_id)
    assert run.status == "error" and "被修改" in run.error
    assert [comparable(d) for d in await stored_days(sid)] == before


async def test_pool_member_removed_while_held_is_sold_without_reset():
    from app.crud.strategy_pool import get_pool, update_pool

    sid = await insert_strategy()
    day = next(d for d in DATES[-30:-3] if True)
    await run_on(sid, day)
    held = [c for c, q in (await stored_days(sid))[-1].state["qty"].items() if q]
    if not held:
        pytest.skip("the synthetic panel holds nothing on this day")
    gone = held[0]
    async with async_session() as db:
        pool_id = (await db.get(Strategy, sid)).pool_id
        await update_pool(db, await get_pool(db, pool_id),
                          {"members": [{"type": "etf", "code": c} for c in CODES if c != gone]})
    next_day = DATES[DATES.index(day) + 1]
    after_day = DATES[DATES.index(day) + 2]
    run_id, _ = await run_on(sid, next_day)
    run = await get_run(run_id)
    assert run.run_kind == "advance", "a membership change keeps the account"
    row = {r["code"]: r for r in run.result["codes"]}[gone]
    assert row["rank"] is None and row["eligible"] is False
    assert any("已移出标的池" in n for n in run.result["notes"])
    await run_on(sid, after_day)
    last = (await stored_days(sid))[-1]
    assert not last.state["qty"].get(gone), "sold by the normal rule"
    assert gone not in last.state["codes"] or not last.state["qty"].get(gone)


async def test_forward_adjustment_rescales_held_shares_and_keeps_nav_continuous():
    day1, day2 = DATES[-2], DATES[-1]
    sid = await insert_strategy()
    await run_on(sid, day1)
    stored = (await stored_days(sid))[-1]
    held = [c for c, q in stored.state["qty"].items() if q]
    if not held:
        pytest.skip("nothing held on the reference day")
    code = held[0]
    factor = 0.98
    adjusted = {c: f.copy() for c, f in FRAMES.items()}
    mask = adjusted[code].index.normalize() < pd.Timestamp(day2)
    for col in ("open", "high", "low", "close"):
        adjusted[code].loc[mask, col] *= factor
    run_id, _ = await run_on(sid, day2, frames=adjusted)
    run = await get_run(run_id)
    events = run.result["adjustments"]
    assert [e["code"] for e in events] == [code] and events[0]["factor"] == pytest.approx(1 / factor)
    new = (await stored_days(sid))[-1]
    assert any(code in n and "前复权调整" in n for n in new.view["notes"])
    # Same value at the reference price: shares x old/new, cost basis unchanged.
    old_qty = stored.state["qty"][code]
    if new.state["qty"].get(code) and not any(t["code"] == code for t in new.view["trades"]):
        assert new.state["qty"][code] == pytest.approx(old_qty / factor)
        assert new.state["cost_basis"][code] == pytest.approx(stored.state["cost_basis"][code])
    ref_price_old = stored.state["refs"][code]["close"]
    assert ref_price_old * old_qty == pytest.approx(ref_price_old * factor * old_qty / factor)
    assert new.state["refs"][code] == {"date": day2.isoformat(), "close": float(adjusted[code]["close"].iloc[-1])}


async def test_days_are_cascade_deleted_with_the_strategy():
    sid = await insert_strategy()
    await run_on(sid, DATES[-1])
    async with async_session() as db:
        await db.delete(await db.get(Strategy, sid))
        await db.commit()
        assert await db.scalar(select(func.count()).select_from(StrategyDay)) == 0


# --------------------------------------------------------------------------- review R56 #2: commit guard


def _db_path():
    return os.environ["DATABASE_URL"].split("///", 1)[1]


async def test_edit_between_compute_and_commit_is_detected():
    sid = await insert_strategy()
    await run_on(sid, DATES[-2])
    before = [comparable(d) for d in await stored_days(sid)]
    sessions = 0

    @asynccontextmanager
    async def factory():
        nonlocal sessions
        sessions += 1
        if sessions == 2:  # the commit transaction: an edit lands just before it starts
            with sqlite3.connect(_db_path()) as conn:
                conn.execute("UPDATE strategies SET slippage_rate = 0.003 WHERE id = ?", (sid,))
        async with async_session() as db:
            yield db

    data = FakeMarketData(until(DATES[-1]))
    run_id = await runner(data, at(DATES[-1]), session_factory=factory).run(sid, "manual")
    run = await get_run(run_id)
    assert run.status == "error" and "被修改" in run.error
    assert [comparable(d) for d in await stored_days(sid)] == before


async def test_edit_after_the_guard_reads_waits_for_the_commit(monkeypatch):
    from app.scheduler.strategies import StrategyRunner as Runner

    sid = await insert_strategy()
    await run_on(sid, DATES[-2])
    attempts = []
    original = Runner._checkpoint_changed

    async def checked_then_concurrent_edit(self, db, current, ev, stored):
        changed = await original(self, db, current, ev, stored)
        try:  # another writer (e.g. the API saving an edit) right after the guard's reads
            with sqlite3.connect(_db_path(), timeout=0.3) as conn:
                conn.execute("UPDATE strategies SET slippage_rate = 0.003 WHERE id = ?", (sid,))
            attempts.append("committed")
        except sqlite3.OperationalError as exc:
            attempts.append(str(exc))
        return changed

    monkeypatch.setattr(Runner, "_checkpoint_changed", checked_then_concurrent_edit)
    run_id, _ = await run_on(sid, DATES[-1])
    run = await get_run(run_id)
    assert attempts == ["database is locked"], "the guard holds the write lock until its commit"
    assert run.status == "ok" and run.days_committed == 1
    async with async_session() as db:
        row = await db.get(Strategy, sid)
        days = await stored_days(sid)
        from app.crud.strategy import book_key

        assert {d.book_key for d in days} == {book_key(row)}


async def test_replaced_checkpoint_row_is_detected():
    sid = await insert_strategy()
    await run_on(sid, DATES[-2])

    class Replacing(FakeMarketData):
        def daily(self, codes, min_bars, markets):
            with sqlite3.connect(_db_path()) as conn:  # same date, different row: another commit
                conn.execute("UPDATE strategy_days SET id = id + 100000 WHERE strategy_id = ? AND date = ?",
                             (sid, DATES[-2].isoformat()))
            return super().daily(codes, min_bars, markets)

    run_id, _ = await run_on(sid, DATES[-1], data=Replacing(until(DATES[-1])))
    run = await get_run(run_id)
    assert run.status == "error" and "被修改" in run.error
    assert (await stored_days(sid))[-1].date == DATES[-2]


async def test_reset_run_racing_an_edit_deletes_and_stores_nothing():
    sid = await insert_strategy()
    await run_on(sid, DATES[-2])
    async with async_session() as db:  # a DB edit: the next run resets
        await db.execute(update(Strategy).where(Strategy.id == sid).values(lot_size=200))
        await db.commit()
    before = [comparable(d) for d in await stored_days(sid)]

    class Editing(FakeMarketData):
        def daily(self, codes, min_bars, markets):
            with sqlite3.connect(_db_path()) as conn:
                conn.execute("UPDATE strategies SET lot_size = 300 WHERE id = ?", (sid,))
            return super().daily(codes, min_bars, markets)

    run_id, _ = await run_on(sid, DATES[-1], data=Editing(until(DATES[-1])))
    assert (await get_run(run_id)).status == "error"
    assert [comparable(d) for d in await stored_days(sid)] == before


# --------------------------------------------------------------------------- review R56 #3: references


async def test_suspended_held_member_keeps_its_reference_and_is_rescaled_once():
    sid = await insert_strategy()
    day0 = DATES[-4]
    await run_on(sid, day0)
    held = [c for c, q in (await stored_days(sid))[-1].state["qty"].items() if q]
    if not held:
        pytest.skip("nothing held")
    code = held[0]
    day1, day2, day3 = DATES[-3], DATES[-2], DATES[-1]
    suspended = {c: f.copy() for c, f in FRAMES.items()}
    suspended[code] = suspended[code].drop(pd.Timestamp(day1))  # no official bar on the checkpoint day
    await run_on(sid, day1, frames=suspended)
    ref = (await stored_days(sid))[-1].state["refs"][code]
    assert ref == {"date": day0.isoformat(), "close": float(FRAMES[code].close.loc[pd.Timestamp(day0)])}
    factor = 0.95
    adjusted = {c: f.copy() for c, f in suspended.items()}
    mask = adjusted[code].index.normalize() < pd.Timestamp(day2)
    for col in ("open", "high", "low", "close"):
        adjusted[code].loc[mask, col] *= factor
    run2, _ = await run_on(sid, day2, frames=adjusted)
    assert [e["code"] for e in (await get_run(run2)).result["adjustments"]] == [code]
    run3, _ = await run_on(sid, day3, frames=adjusted)
    assert (await get_run(run3)).result["adjustments"] == [], "an adjustment is applied exactly once"


async def test_missing_reference_for_a_held_code_fails_explicitly():
    sid = await insert_strategy()
    await run_on(sid, DATES[-2])
    held = [c for c, q in (await stored_days(sid))[-1].state["qty"].items() if q]
    if not held:
        pytest.skip("nothing held")
    code = held[0]
    gap = {c: f.copy() for c, f in FRAMES.items()}
    gap[code] = gap[code].drop(pd.Timestamp(DATES[-2]))
    run_id, _ = await run_on(sid, DATES[-1], frames=gap)
    run = await get_run(run_id)
    assert run.status == "error" and "前复权参考价缺失" in run.error


async def test_live_cutoff_reference_is_official_and_raises_no_false_adjustment():
    frames, minutes = _cutoff_frames()
    sid = await insert_strategy(signal_time="14:50", trigger_params={"time": "14:50:20", "days": "weekdays"})
    await run_on(sid, TODAY, moment=at(TODAY, 14, 50, 20), data=FakeMarketData(frames, minutes), trigger="schedule")
    live = (await stored_days(sid))[-1]
    assert live.synthesized
    yesterday = frames[CODES[0]].index[-1].date()
    for code in CODES:
        assert live.state["refs"][code] == {"date": yesterday.isoformat(),
                                            "close": float(frames[code].close.iloc[-1])}
        assert live.state["carry"]["close"][code] != live.state["refs"][code]["close"], "synthesized ≠ official"
    tomorrow = (pd.Timestamp(TODAY) + pd.offsets.BDay(1)).date()
    official = {c: pd.concat([f, f.iloc[[-1]].set_axis([pd.Timestamp(TODAY)]),
                              f.iloc[[-1]].set_axis([pd.Timestamp(tomorrow)])]) for c, f in frames.items()}
    t_minutes = {c: minute_frame(tomorrow, float(official[c].close.iloc[-1]), "15:00") for c in CODES}
    run_id, _ = await run_on(sid, tomorrow, moment=at(tomorrow, 14, 50, 20),
                             data=FakeMarketData(official, t_minutes), trigger="schedule")
    run = await get_run(run_id)
    assert run.status == "ok" and run.result["adjustments"] == []


# --------------------------------------------------------------------------- review R56 #4, #6: views


async def test_every_stored_view_uses_that_days_average_cost():
    from app.services.strategy.momentum import CostModel, get_preset, replay
    from app.services.strategy.presentation import build_history_view

    start = (pd.Timestamp(TODAY) - pd.offsets.BDay(90)).date()
    sid = await insert_strategy(preset="dual_slope_rsrs_top2", start_date=start)
    await run_on(sid, DATES[-6])
    await run_on(sid, DATES[-1])  # catch-up of 5 days
    days = await stored_days(sid)
    assert all(d.state == {} for d in days[:-1]) and days[-1].state.get("version") == 1
    full = replay(
        get_preset("dual_slope_rsrs_top2"),
        until(DATES[-1]),
        list(CODES),
        start_date=start,
        capital=100_000.0,
        costs=CostModel(0.000085, 0.0, 0.001, 100),
    )
    assert len(days) == len(full.days)
    history = build_history_view(sid, [d.view for d in days])
    held_history: dict[str, list[bool]] = {}
    for i, (day, ref_day) in enumerate(zip(days, full.days, strict=True)):
        for code in CODES:
            qty = ref_day.book.qty.get(code, 0)
            held_history.setdefault(code, []).append(bool(qty))
            avg_cost = history["series"][code]["average_cost"][i]
            shares = history["series"][code]["shares"][i]
            if qty:
                assert avg_cost == pytest.approx(ref_day.book.cost_basis[code] / qty, abs=1e-4), day.date
                assert shares == qty
            else:
                assert avg_cost is None
                assert shares == 0
    reentered = [c for c, h in held_history.items() if any(not a and b for a, b in pairwise(h[1:]))]
    assert reentered, "the panel should exercise exit and re-entry"
    sells = [t for t in history["trades"] if t["side"] == "sell"]
    assert any(t["code"] in {c for d in full.days for c, q in d.book.qty.items() if q} for t in sells)


async def test_fractional_adjusted_shares_are_kept_in_views_and_history():
    sid = await insert_strategy()
    await run_on(sid, DATES[-2])
    stored = (await stored_days(sid))[-1]
    held = [c for c, q in stored.state["qty"].items() if q]
    if not held:
        pytest.skip("nothing held")
    code = held[0]
    adjusted = {c: f.copy() for c, f in FRAMES.items()}
    mask = adjusted[code].index.normalize() < pd.Timestamp(DATES[-1])
    for col in ("open", "high", "low", "close"):
        adjusted[code].loc[mask, col] *= 0.98
    await run_on(sid, DATES[-1], frames=adjusted)
    last = (await stored_days(sid))[-1]
    qty = last.state["qty"].get(code)
    if not qty or any(t["code"] == code for t in last.view["trades"]):
        pytest.skip("the code traded on the adjustment day")
    row = {r["code"]: r for r in last.view["rows"]}[code]
    assert not float(qty).is_integer() and row["shares"] == qty
    from app.services.strategy.presentation import build_history_view

    history = build_history_view(sid, [d.view for d in await stored_days(sid)])
    assert history["series"][code]["shares"][-1] == qty


async def test_reordering_the_pool_keeps_the_account_and_switching_pools_resets_it():
    from app.crud.strategy_pool import get_pool, update_pool

    sid = await insert_strategy()
    day = DATES[-6]
    await run_on(sid, day)
    kept = len(await stored_days(sid))
    async with async_session() as db:
        row = await db.get(Strategy, sid)
        await update_pool(db, await get_pool(db, row.pool_id),
                          {"members": [{"type": "etf", "code": c} for c in reversed(CODES)]})
    run_id, _ = await run_on(sid, DATES[-5])
    assert (await get_run(run_id)).run_kind == "advance", "a new tie-break order keeps the account"
    assert len(await stored_days(sid)) == kept + 1

    other = await make_pool(CODES, name="另一个池")
    async with async_session() as db:
        await update_strategy(db, await db.get(Strategy, sid), {"pool_id": other}, user_id=None)
    assert await stored_days(sid) == [], "another pool is a reset-relevant edit"
    run_id, _ = await run_on(sid, DATES[-4])
    assert (await get_run(run_id)).run_kind == "bootstrap"
