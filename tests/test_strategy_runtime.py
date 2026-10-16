"""Strategy runtime: pool resolution, direct fetch, trading-day and minute rules (task 4.2)."""

from __future__ import annotations

from datetime import date, datetime, time

import pandas as pd
import pytest

from app.services.scheduler.universe import UniverseMember
from app.services.strategy.runtime import (
    StrategyRunError,
    StrategySpec,
    effective_boundary,
    evaluate,
    resolve_pool,
)
from tests.strategy_helpers import (
    CODES,
    TODAY,
    FakeMarketData,
    at,
    daily_frames,
    ensure_user,
    fixed_clock,
    minute_frame,
    reset_strategy_tables,
    strategy_values,
)

AT_CLOSE = datetime.combine(TODAY, time(15, 30))
AT_CUTOFF = datetime.combine(TODAY, time(14, 50, 20))


def spec(**overrides) -> StrategySpec:
    from app.crud.strategy import check_definition

    data = check_definition(strategy_values(**overrides))

    class Row:
        pass

    row = Row()
    for k, v in data.items():
        setattr(row, k, v)
    row.id = 1
    return StrategySpec.from_row(row)


def members(codes=CODES, markets=None):
    markets = markets or {}
    return [UniverseMember("etf", c, f"N{c}", markets.get(c)) for c in codes]


def cutoff_spec():
    return spec(signal_time="14:50", trigger_params={"time": "14:50:20", "days": "weekdays"})


def today_minutes(until="15:00", codes=CODES, frames=None):
    frames = frames or daily_frames()
    return {c: minute_frame(TODAY, float(frames[c].close.iloc[-2]), until) for c in codes}


# --------------------------------------------------------------------------- pool


@pytest.fixture
async def db_setup():
    await reset_strategy_tables()
    yield


async def test_list_pool_keeps_order_and_routes_markets(db_setup):
    from app.core.database import async_session

    s = spec(pool_codes=[{"type": "etf", "code": "518880"}, {"type": "futures", "code": "AU8888"},
                         {"type": "etf", "code": "159915"}])
    async with async_session() as db:
        pool = await resolve_pool(db, s)
    assert [m.code for m in pool] == ["518880", "AU8888", "159915"]
    assert pool[1].market and pool[1].market.startswith("cn_future")


async def test_group_pool_is_ordered_by_code_and_deleted_group_fails(db_setup):
    from app.core.database import async_session
    from app.crud.group import add_instrument_to_group, create_group
    from app.crud.instrument import create_instrument
    from app.models.instrument import Group, InstrumentType

    user = await ensure_user("runtime-user")
    async with async_session() as db:
        group = await create_group(db, user.id, "pool", InstrumentType.ETF)
        for code in ("518880", "159915", "510300"):
            inst = await create_instrument(db, user.id, InstrumentType.ETF, code, f"N{code}")
            await add_instrument_to_group(db, user.id, group, inst.id)
        s = spec(pool_kind="group", group_id=group.id, pool_codes=[])
        pool = await resolve_pool(db, s)
        assert [m.code for m in pool] == ["159915", "510300", "518880"]
        await db.delete(await db.get(Group, group.id))
        await db.commit()
        with pytest.raises(StrategyRunError, match="分组已删除"):
            await resolve_pool(db, s)


def test_duplicate_codes_fail_listing_each_occurrence():
    from app.services.strategy.runtime import _check_identity

    with pytest.raises(StrategyRunError, match=r"159915 \(etf, fund\)"):
        _check_identity([UniverseMember("etf", "159915", ""), UniverseMember("fund", "159915", "")])


# --------------------------------------------------------------------------- daily fetch


def test_close_mode_routes_markets_and_counts_history():
    data = FakeMarketData(daily_frames())
    ev = evaluate(spec(), members(markets={"518880": "cn_etf"}), data, trigger="schedule", clock=fixed_clock(AT_CLOSE))
    assert ev.status == "ok" and ev.signal_basis == "close" and ev.as_of == TODAY
    codes, min_bars, markets = data.daily_calls[0]
    assert codes == list(CODES) and markets == {"518880": "cn_etf"}
    assert min_bars >= 26 + 40
    assert data.minute_calls == []


def test_straggler_is_reasked_once():
    data = FakeMarketData(daily_frames(), omit_first=("159915",))
    ev = evaluate(spec(), members(), data, trigger="schedule", clock=fixed_clock(AT_CLOSE))
    assert ev.status == "ok"
    assert [c[0] for c in data.daily_calls] == [list(CODES), ["159915"]]


def test_member_without_data_fails_naming_it():
    data = FakeMarketData(daily_frames(), never=("159915",))
    with pytest.raises(StrategyRunError, match="159915"):
        evaluate(spec(), members(), data, trigger="schedule", clock=fixed_clock(AT_CLOSE))


def stored_from(ev, upto: int | None = None):
    """A StoredBook as the runner would load it after committing ``ev``'s days (through ``upto``)."""
    from types import SimpleNamespace

    from app.services.strategy.presentation import committed_views
    from app.services.strategy.runtime import book_to_json, stored_book

    k = (ev.committed if upto is None else upto) - 1
    day = ev.result.days[k]
    view = committed_views(ev)[k]
    row = SimpleNamespace(id=1, book_key=ev.book_key, view=view,
                          state=book_to_json(day.book, members=ev.members, refs=ev.refs[k]))
    return stored_book(row)


def test_scheduled_close_run_without_todays_bar_catches_up_or_skips():
    frames = daily_frames(include_end=False)
    ev = evaluate(spec(), members(), FakeMarketData(frames), trigger="schedule", clock=fixed_clock(AT_CLOSE))
    assert ev.status == "ok" and ev.as_of < TODAY and ev.committed == len(ev.result.days), "settled days commit"
    again = evaluate(spec(), members(), FakeMarketData(frames), trigger="schedule", clock=fixed_clock(AT_CLOSE),
                     stored=stored_from(ev))
    assert again.status == "skipped" and "今日无日线" in again.reason, "nothing new: skipped"
    manual = evaluate(spec(), members(), FakeMarketData(frames), trigger="manual", clock=fixed_clock(AT_CLOSE),
                      stored=stored_from(ev))
    assert manual.status == "ok" and manual.kind == "preview"


def test_delayed_publication_still_commits_missed_settled_days():
    frames = daily_frames(include_end=False)
    first = evaluate(spec(), members(), FakeMarketData(frames), trigger="manual", clock=fixed_clock(AT_CLOSE))
    lagging = stored_from(first, upto=first.committed - 3)
    ev = evaluate(spec(), members(), FakeMarketData(frames), trigger="schedule", clock=fixed_clock(AT_CLOSE),
                  stored=lagging)
    assert ev.status == "ok" and ev.kind == "advance" and ev.committed == 3 and ev.as_of < TODAY


def test_weekend_scheduled_run_catches_up_or_skips_and_manual_uses_friday():
    saturday = at(10, 0, day=date(2026, 10, 17))
    frames = daily_frames(end=date(2026, 10, 16))
    boot = evaluate(spec(), members(), FakeMarketData(frames), trigger="schedule", clock=fixed_clock(saturday))
    assert boot.status == "ok" and boot.as_of == date(2026, 10, 16), "a weekend run still commits settled days"
    data = FakeMarketData(frames)
    ev = evaluate(spec(), members(), data, trigger="schedule", clock=fixed_clock(saturday), stored=stored_from(boot))
    assert ev.status == "skipped" and data.daily_calls == [], "up to date: skipped without fetching"
    lagging = evaluate(spec(), members(), FakeMarketData(frames), trigger="schedule", clock=fixed_clock(saturday),
                       stored=stored_from(boot, upto=boot.committed - 2))
    assert lagging.status == "ok" and lagging.committed == 2
    ev = evaluate(cutoff_spec(), members(), FakeMarketData(frames), trigger="manual", clock=fixed_clock(saturday))
    assert ev.status == "ok" and ev.as_of == date(2026, 10, 16) and ev.signal_basis == "close"


# --------------------------------------------------------------------------- cutoff / minutes


def test_boundary_mapping():
    cut = time(14, 50)
    assert effective_boundary(cut, datetime.combine(TODAY, time(9, 20))) is None
    assert effective_boundary(cut, datetime.combine(TODAY, time(10, 53, 30))) == time(10, 53)
    assert effective_boundary(cut, datetime.combine(TODAY, time(12, 10))) == time(11, 30)
    assert effective_boundary(cut, datetime.combine(TODAY, time(14, 50, 20))) == time(14, 50)
    assert effective_boundary(cut, datetime.combine(TODAY, time(15, 3))) == time(14, 50)


def test_cutoff_run_synthesizes_only_today_and_ignores_the_post_cutoff_tail():
    frames = daily_frames()
    data = FakeMarketData(frames, today_minutes("14:55", frames=frames))
    ev = evaluate(cutoff_spec(), members(), data, trigger="schedule", clock=fixed_clock(AT_CUTOFF))
    assert ev.status == "ok" and ev.signal_basis == "cutoff 14:50"
    assert ev.today.stale == {} and ev.today.rereads == 0
    _, start, _ = data.minute_calls[0]
    assert start == datetime.combine(TODAY, time(0, 0))     # never earlier than today
    assert len(data.minute_calls) == 1
    bar = ev.today.bars["510300"]
    expected = minute_frame(TODAY, float(frames["510300"].close.iloc[-2]), "14:50")
    assert bar["close"] == pytest.approx(expected.close.iloc[-1])
    last = ev.result.last
    assert last.date == pd.Timestamp(TODAY)
    assert ev.result.panel.raw["close"]["510300"].iloc[-1] == pytest.approx(expected.close.iloc[-1])


def test_stale_member_is_reread_twice_then_flagged():
    frames = daily_frames()
    behind = today_minutes(frames=frames)
    behind["510500"] = minute_frame(TODAY, 12.0, "14:47")
    sleeps = []
    data = FakeMarketData(frames, [today_minutes("14:50", frames=frames) | {"510500": behind["510500"]}])
    ev = evaluate(cutoff_spec(), members(), data, trigger="schedule", clock=fixed_clock(AT_CUTOFF),
                  sleep=sleeps.append)
    assert ev.today.stale == {"510500": "14:47"} and ev.today.rereads == 2
    assert sleeps == [10.0, 10.0]
    assert [c[0] for c in data.minute_calls[1:]] == [["510500"], ["510500"]]


def test_lagging_member_recovering_on_reread_is_not_stale():
    frames = daily_frames()
    first = today_minutes("14:50", frames=frames) | {"510500": minute_frame(TODAY, 12.0, "14:48")}
    second = {"510500": minute_frame(TODAY, 12.0, "14:50")}
    data = FakeMarketData(frames, [first, second])
    ev = evaluate(cutoff_spec(), members(), data, trigger="schedule", clock=fixed_clock(AT_CUTOFF), sleep=lambda s: None)
    assert ev.today.stale == {} and ev.today.rereads == 1


def test_fresh_pre_cutoff_manual_run_is_partial_without_rereads():
    frames = daily_frames()
    at = datetime.combine(TODAY, time(10, 53, 30))
    data = FakeMarketData(frames, today_minutes("10:53", frames=frames))
    ev = evaluate(cutoff_spec(), members(), data, trigger="manual", clock=fixed_clock(at), sleep=pytest.fail)
    assert ev.signal_basis == "partial 10:53" and ev.today.stale == {}


def test_stale_pre_cutoff_manual_run():
    frames = daily_frames()
    at = datetime.combine(TODAY, time(10, 53, 30))
    mins = today_minutes("10:53", frames=frames) | {"510300": minute_frame(TODAY, 10.0, "10:50")}
    ev = evaluate(cutoff_spec(), members(), FakeMarketData(frames, mins), trigger="manual", clock=fixed_clock(at),
                  sleep=lambda s: None)
    assert ev.today.stale == {"510300": "10:50"}


def test_lunch_boundary_is_1130_and_not_stale():
    frames = daily_frames()
    at = datetime.combine(TODAY, time(12, 10))
    ev = evaluate(cutoff_spec(), members(), FakeMarketData(frames, today_minutes("11:30", frames=frames)),
                  trigger="manual", clock=fixed_clock(at), sleep=pytest.fail)
    assert ev.signal_basis == "partial 11:30" and ev.today.stale == {}


def test_member_without_minutes_today_is_suspended():
    frames = daily_frames()
    mins = today_minutes("14:50", frames=frames)
    del mins["159915"]
    ev = evaluate(cutoff_spec(), members(), FakeMarketData(frames, mins), trigger="schedule",
                  clock=fixed_clock(AT_CUTOFF), sleep=lambda s: None)
    assert ev.today.suspended == ["159915"]
    assert pd.isna(ev.result.panel.raw["close"]["159915"].iloc[-1])


def test_holiday_cutoff_run_is_skipped_when_nothing_new_and_catches_up_otherwise():
    frames = daily_frames(include_end=False)
    boot = evaluate(cutoff_spec(), members(), FakeMarketData(frames, {}), trigger="schedule",
                    clock=fixed_clock(AT_CUTOFF))
    assert boot.status == "ok" and boot.as_of < TODAY and boot.today is None
    ev = evaluate(cutoff_spec(), members(), FakeMarketData(frames, {}), trigger="schedule",
                  clock=fixed_clock(AT_CUTOFF), stored=stored_from(boot))
    assert ev.status == "skipped" and "分钟" in ev.reason
    # Review R56 #5: a lagging account with two settled official days and no minutes today.
    lagging = evaluate(cutoff_spec(), members(), FakeMarketData(frames, {}), trigger="schedule",
                       clock=fixed_clock(AT_CUTOFF), stored=stored_from(boot, upto=boot.committed - 2))
    assert lagging.status == "ok" and lagging.committed == 2 and lagging.as_of == boot.as_of


def test_late_1459_run_keeps_the_cutoff_and_is_flagged():
    frames = daily_frames()
    s = spec(signal_time="14:59", trigger_params={"time": "14:59:10", "days": "weekdays"})
    start, finish = datetime.combine(TODAY, time(15, 0, 5)), datetime.combine(TODAY, time(15, 0, 40))
    ev = evaluate(s, members(), FakeMarketData(frames, today_minutes("15:00", frames=frames)), trigger="schedule",
                  clock=fixed_clock(start, finish), sleep=lambda s: None)
    assert ev.signal_basis == "cutoff 14:59" and ev.late is True


# --------------------------------------------------------------------------- review B1 #6


@pytest.mark.parametrize(
    ("moment", "minutes"),
    [(at(8, 50), None), (AT_CUTOFF, {})],
    ids=["pre-open", "no-minutes-today"],
)
def test_manual_cutoff_run_without_a_synthesized_today_ignores_todays_official_row(moment, minutes):
    frames = daily_frames()  # the provider already returns a (possibly partial) row dated today
    assert frames[CODES[0]].index[-1].date() == TODAY
    previous = frames[CODES[0]].index[-2].date()
    ev = evaluate(cutoff_spec(), members(), FakeMarketData(frames, minutes), trigger="manual",
                  clock=fixed_clock(moment), sleep=lambda s: None)
    assert ev.status == "ok" and ev.today is None and ev.signal_basis == "close"
    assert ev.as_of == previous and ev.result.panel.index[-1].date() == previous
    trimmed = {c: f.iloc[:-1] for c, f in frames.items()}
    reference = evaluate(cutoff_spec(), members(), FakeMarketData(trimmed, minutes),
                         trigger="manual", clock=fixed_clock(moment), sleep=lambda s: None)
    assert ev.result.last.nav == reference.result.last.nav


def test_close_strategy_keeps_using_todays_official_close():
    ev = evaluate(spec(), members(), FakeMarketData(daily_frames()), trigger="manual", clock=fixed_clock(AT_CLOSE))
    assert ev.as_of == TODAY
