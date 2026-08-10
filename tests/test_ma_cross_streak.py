"""Tests for the golden / dead cross streak job and its shared streak helper.

The count is a *state* run, not an event: the bar a cross happens on is the first
bar of a new state, so a streak of one is "crossed on this bar". Several of these
pin that boundary, because the `[1, n]` hit range is meaningless without it.
"""

import pandas as pd
import pytest
from sqlalchemy import delete

from app.core.config import get_settings
from app.crud import group as group_crud
from app.crud import instrument as instrument_crud
from app.crud.user import create_user
from app.models.instrument import Group, Instrument, InstrumentGroupLink, InstrumentType
from app.models.user import User
from app.services.analysis.ma_cross_streak import cross_state_streak
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs.ma_cross_streak import ma_cross_streak, validate

FAST, SLOW = 3, 5


def _closes(golden_for: int, *, lead: int = 40) -> list[float]:
    """Closes whose cross streak is exactly *golden_for* (negative for dead).

    A long fall then a sharp rise (or the reverse). The averages take one bar to
    actually cross after the reversal starts, so the run is one shorter than the
    reversal -- measured, not assumed, and asserted below so a change in the
    indicator surfaces here rather than as a confusing off-by-one in a test that
    looks like it is about something else.
    """
    hold = abs(golden_for) + 1
    if golden_for >= 0:
        closes = [100.0 - i for i in range(lead)] + [60.0 + 8.0 * i for i in range(hold)]
    else:
        closes = [10.0 + i for i in range(lead)] + [50.0 - 8.0 * i for i in range(hold)]
    assert _streak_of(closes) == golden_for, "fixture does not produce the streak it claims"
    return closes


def _streak_of(closes: list[float]) -> int | None:
    """The signed streak the job would compute for this series."""
    from app.services.indicators import get_engine, indicator_column

    frame = pd.DataFrame({"close": closes})
    get_engine().ma_cross(frame, fast=FAST, slow=SLOW)
    return cross_state_streak(frame[indicator_column("ma_cross", fast=FAST, slow=SLOW)])


class _FakeKline:
    def __init__(self, series: dict[str, list[float]]) -> None:
        self._series = series

    async def fetch(self, code, freq, bars=300, market=None):
        closes = self._series.get(code)
        return None if closes is None else pd.DataFrame({"close": closes})

    async def fetch_many(self, codes, freq, bars=300, markets=None):
        return {c: await self.fetch(c, freq, bars) for c in codes}


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(InstrumentGroupLink))
        await db.execute(delete(Instrument))
        await db.execute(delete(Group))
        await db.execute(delete(User))
        await db.commit()


def _ctx(db, series: dict[str, list[float]]) -> JobContext:
    return JobContext(db=db, kline=_FakeKline(series), settings=get_settings())


async def _run(series, **params):
    from app.core.database import async_session

    async with async_session() as db:
        return await ma_cross_streak(
            _ctx(db, series), None, frequency="1d", fast=FAST, slow=SLOW, **params
        )


async def _seed_group(codes: list[str]) -> int:
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "cross_user", "pw12345678")
        group = await group_crud.create_group(db, user.id, "观察", InstrumentType.ETF)
        for code in codes:
            row = await instrument_crud.create_instrument(
                db, user.id, InstrumentType.ETF, code, code
            )
            await group_crud.add_instrument_to_group(db, user.id, group, row.id)
        return group.id


# --- the shared helper ------------------------------------------------------


def test_the_helper_signs_the_count_by_the_state():
    assert cross_state_streak(pd.Series([-1, -1, 1, 1, 1])) == 3
    assert cross_state_streak(pd.Series([1, 1, -1, -1])) == -2


def test_the_helper_stops_at_a_gap():
    """A NaN inside the run ends it: the state before the gap is not known to be
    the same state."""
    assert cross_state_streak(pd.Series([1, float("nan"), 1, 1])) == 2


def test_an_undetermined_latest_bar_is_not_a_run_of_zero():
    """Too little history to warm the slow average must be distinguishable from
    a genuine zero, or the instrument would be reported as just-crossed."""
    assert cross_state_streak(pd.Series([1, 1, float("nan")])) is None
    assert cross_state_streak(pd.Series([], dtype=float)) is None


async def test_a_series_of_exactly_the_slow_period_is_evaluated():
    """The measurement can determine a state from exactly `slow` bars; a bar-count
    guard of the job's own would have skipped it while claiming "not enough"."""
    closes = [10.0 - i for i in range(SLOW - 1)] + [100.0]
    assert len(closes) == SLOW
    assert _streak_of(closes) == 1

    out = await _run({"A": closes}, code="A", hit_range=[1, 1])
    assert out["payload"] is not None
    assert out["payload"]["streak"] == 1


# --- the hit range ----------------------------------------------------------


async def test_a_streak_inside_the_range_is_reported():
    out = await _run({"A": _closes(2)}, code="A", hit_range=[1, 3])
    assert out["payload"] is not None
    assert out["payload"]["streak"] == 2


async def test_a_cross_on_the_latest_bar_is_a_streak_of_one():
    """The boundary the whole `[1, n]` range rests on."""
    out = await _run({"A": _closes(1)}, code="A", hit_range=[1, 1])
    assert out["payload"] is not None
    assert out["payload"]["streak"] == 1


async def test_a_streak_outside_the_range_is_not_reported():
    out = await _run({"A": _closes(12)}, code="A", hit_range=[1, 3])
    assert out["payload"] is None
    assert out["state"]["streak"] == 12


# --- direction --------------------------------------------------------------


async def test_watching_golden_ignores_a_dead_instrument():
    out = await _run({"A": _closes(-2)}, code="A", direction="golden", hit_range=[1, 3])
    assert out["payload"] is None


async def test_watching_dead_ignores_a_golden_instrument():
    out = await _run({"A": _closes(2)}, code="A", direction="dead", hit_range=[1, 3])
    assert out["payload"] is None


async def test_either_direction_reports_both_and_each_says_which():
    gid = await _seed_group(["G", "D"])
    out = await _run(
        {"G": _closes(2), "D": _closes(-2)},
        group_id=gid,
        direction="any",
        hit_range=[1, 3],
    )
    by_code = {h["code"]: h["direction"] for h in out["payload"]["matched"]}
    assert by_code == {"G": "golden", "D": "dead"}


# --- configuration ----------------------------------------------------------


def test_a_fast_period_not_shorter_than_slow_is_rejected():
    """The indicator would still compute, but its +1 would mean the *shorter*
    average is below the longer one, so every reported 金叉 would be a dead
    cross."""
    with pytest.raises(ValueError, match="fast.*shorter.*slow"):
        validate(code="A", frequency="1d", fast=60, slow=20)
    with pytest.raises(ValueError, match="fast.*shorter.*slow"):
        validate(code="A", frequency="1d", fast=20, slow=20)


def test_a_sensible_pair_is_accepted():
    checked = validate(code="A", frequency="1d", fast=20, slow=60)
    assert (checked["fast"], checked["slow"]) == (20, 60)


def test_targeting_requires_exactly_one_of_code_or_universe():
    with pytest.raises(ValueError, match="not both"):
        validate(code="A", frequency="1d", group_id=1)
    with pytest.raises(ValueError, match="requires"):
        validate(frequency="1d")


def test_an_unknown_direction_is_rejected():
    with pytest.raises(ValueError, match="direction"):
        validate(code="A", frequency="1d", direction="sideways")


# --- universe behaviour -----------------------------------------------------


async def test_a_member_without_enough_history_is_skipped():
    gid = await _seed_group(["OK", "SHORT"])
    out = await _run(
        {"OK": _closes(2), "SHORT": [1.0, 2.0, 3.0]},
        group_id=gid,
        hit_range=[1, 3],
    )
    assert [h["code"] for h in out["payload"]["matched"]] == ["OK"]
    assert out["state"]["scanned"] == 2


async def test_nothing_matched_emits_no_payload_but_records_the_run():
    gid = await _seed_group(["A"])
    out = await _run({"A": _closes(12)}, group_id=gid, hit_range=[1, 3])
    assert out["payload"] is None
    assert out["state"] == {"scanned": 1, "matched_count": 0}


async def test_a_hit_carries_every_declared_field():
    """The feed and the email render from `hit_fields`; a key the job forgets to
    record leaves a blank column."""
    from app.services.scheduler.registry import job_registry

    out = await _run({"A": _closes(2)}, code="A", hit_range=[1, 3])
    hit = out["payload"]
    declared = job_registry.get("ma_cross_streak").hit_fields
    for field in declared:
        assert field.key in hit, f"hit is missing {field.key}"
    # Templates reference other keys too; those must be present as well.
    assert {"frequency", "fast", "slow"} <= set(hit)
    assert (hit["code"], hit["type"], hit["name"]) == ("A", "", "")


async def test_the_fetch_is_deep_enough_to_see_the_range_it_was_asked_about():
    """The window truncates silently: with `slow` bars spent warming the average,
    a run longer than the remainder is reported as exactly the remainder. A job
    asking for `[20, 999]` would report every long-held instrument as the same
    artificial number, which reads like a real one."""
    depth: list[int] = []

    class _Recording:
        async def fetch(self, code, freq, bars=300, market=None):
            depth.append(bars)
            return pd.DataFrame({"close": _closes(2)})

        async def fetch_many(self, codes, freq, bars=300, markets=None):
            return {c: await self.fetch(c, freq, bars) for c in codes}

    from app.core.database import async_session

    async with async_session() as db:
        ctx = JobContext(db=db, kline=_Recording(), settings=get_settings())
        await ma_cross_streak(
            ctx, None, frequency="1d", fast=FAST, slow=SLOW, code="A", hit_range=[20, 999]
        )
    # Enough for the slow average plus every bar of the range being asked about.
    assert depth[0] >= SLOW + 999


async def test_a_short_range_does_not_fetch_more_than_it_needs():
    depth: list[int] = []

    class _Recording:
        async def fetch(self, code, freq, bars=300, market=None):
            depth.append(bars)
            return pd.DataFrame({"close": _closes(2)})

        async def fetch_many(self, codes, freq, bars=300, markets=None):
            return {c: await self.fetch(c, freq, bars) for c in codes}

    from app.core.database import async_session

    async with async_session() as db:
        ctx = JobContext(db=db, kline=_Recording(), settings=get_settings())
        await ma_cross_streak(
            ctx, None, frequency="1d", fast=FAST, slow=SLOW, code="A", hit_range=[1, 3]
        )
    assert depth[0] == SLOW + 60
