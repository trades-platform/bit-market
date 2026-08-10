"""Tests for ma_streak universe (group) monitoring and single-code parity."""

import pandas as pd
import pytest
from sqlalchemy import delete

from app.core.config import get_settings
from app.crud import group as group_crud
from app.crud import instrument as instrument_crud
from app.crud.user import create_user
from app.models.instrument import Group, Instrument, InstrumentGroupLink, InstrumentType
from app.models.user import User
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs.ma_streak import ma_streak


def _closes_with_streak(streak: int, *, lead: int = 20) -> list[float]:
    """Close series whose trailing below-SMA streak is exactly ``streak``."""
    rising = [50.0 + i for i in range(lead)]
    low = [1.0] * streak
    return rising + low


class _FakeKline:
    """Serves a preset close series per code."""

    def __init__(self, series: dict[str, list[float]]) -> None:
        self._series = series
        #: The market each read was routed with, so a test can assert on routing.
        self.markets: list[str | None] = []

    async def fetch(self, code, freq, bars=300, market=None):
        self.markets.append(market)
        closes = self._series.get(code)
        if closes is None:
            return None
        return pd.DataFrame({"close": closes})

    async def fetch_many(self, codes, freq, bars=300, markets=None):
        markets = markets or {}
        return {c: await self.fetch(c, freq, bars, markets.get(c)) for c in codes}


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


async def _seed_group(db, members: list[str]) -> int:
    user = await create_user(db, "ma_group_user", "pw12345678")
    group = await group_crud.create_group(db, user.id, "观察池", InstrumentType.CN_STOCK)
    for code in members:
        inst = await instrument_crud.create_instrument(
            db, user.id, InstrumentType.CN_STOCK, code, code
        )
        await group_crud.add_instrument_to_group(db, user.id, group, inst.id)
    return group.id


async def test_group_members_within_range_alerted_together():
    from app.core.database import async_session

    async with async_session() as db:
        gid = await _seed_group(db, ["600000", "600519", "000001"])
        series = {
            "600000": _closes_with_streak(3),   # within [2, 10]
            "600519": _closes_with_streak(5),   # within [2, 10]
            "000001": _closes_with_streak(0),   # not below MA -> excluded
        }
        result = await ma_streak(
            _ctx(db, series),
            None,
            frequency="1d",
            ma_period=5,
            hit_range=(2, 10),
            group_id=gid,
        )

    payload = result["payload"]
    assert payload is not None
    assert payload["matched_count"] == 2
    assert payload["scanned"] == 3
    matched = {h["code"]: h for h in payload["matched"]}
    assert set(matched) == {"600000", "600519"}
    assert matched["600000"]["streak"] == 3
    assert matched["600519"]["streak"] == 5
    assert result["state"]["matched_count"] == 2


async def test_group_no_member_matches_emits_no_payload():
    from app.core.database import async_session

    async with async_session() as db:
        gid = await _seed_group(db, ["600000", "600519"])
        series = {
            "600000": _closes_with_streak(1),  # below range [5, 10]
            "600519": _closes_with_streak(0),  # not below MA
        }
        result = await ma_streak(
            _ctx(db, series),
            None,
            frequency="1d",
            ma_period=5,
            hit_range=(5, 10),
            group_id=gid,
        )

    assert result["payload"] is None
    assert result["state"]["matched_count"] == 0


async def test_single_code_flat_payload_unchanged():
    from app.core.database import async_session

    async with async_session() as db:
        result = await ma_streak(
            _ctx(db, {"600000": _closes_with_streak(3)}),
            None,
            code="600000",
            frequency="1d",
            ma_period=5,
            hit_range=(1, 10),
        )

    # Backward-compatible flat payload (no "matched" aggregation).
    assert result["state"] == {"streak": 3}
    payload = result["payload"]
    assert payload["code"] == "600000"
    assert payload["streak"] == 3
    assert "matched" not in payload
    # Uncatalogued here (nothing seeded): reported, with the type unspecified.
    assert payload["type"] == ""


async def test_hits_carry_the_instrument_type():
    from app.core.database import async_session

    async with async_session() as db:
        gid = await _seed_group(db, ["600000"])
        group_result = await ma_streak(
            _ctx(db, {"600000": _closes_with_streak(3)}),
            None,
            frequency="1d",
            ma_period=5,
            hit_range=(1, 10),
            group_id=gid,
        )
        single_result = await ma_streak(
            _ctx(db, {"600000": _closes_with_streak(3)}),
            None,
            code="600000",
            frequency="1d",
            ma_period=5,
            hit_range=(1, 10),
        )

    assert group_result["payload"]["matched"][0]["type"] == InstrumentType.CN_STOCK.value
    assert single_result["payload"]["type"] == InstrumentType.CN_STOCK.value


async def test_no_target_raises_validation():
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValueError, match="requires a `code` or a group/scope/codes target"):
            await ma_streak(_ctx(db, {}), None, frequency="1d", ma_period=5)


async def test_both_code_and_group_raises():
    from app.core.database import async_session

    async with async_session() as db:
        gid = await _seed_group(db, ["600000"])
        with pytest.raises(ValueError, match="not both"):
            await ma_streak(
                _ctx(db, {"600000": _closes_with_streak(3)}),
                None,
                code="600000",
                frequency="1d",
                ma_period=5,
                group_id=gid,
            )


# --- side selection -----------------------------------------------------------
#
# The two sides share one implementation differing by a single comparison, so
# these check that the comparison is actually selected -- not that two code paths
# agree.


def _closes_with_above_streak(streak: int, *, lead: int = 20) -> list[float]:
    """Close series whose trailing above-SMA streak is exactly ``streak``."""
    falling = [100.0 - i for i in range(lead)]
    high = [500.0] * streak
    return falling + high


async def test_above_counts_closes_over_the_average():
    from app.core.database import async_session

    async with async_session() as db:
        result = await ma_streak(
            _ctx(db, {"600000": _closes_with_above_streak(4)}),
            None,
            code="600000",
            frequency="1d",
            side="above",
            ma_period=5,
            hit_range=(1, 10),
        )

    assert result["payload"]["streak"] == 4
    assert result["payload"]["side"] == "above"


async def test_below_is_unchanged_by_the_side_parameter():
    """The recorded pre-change behaviour, asserted rather than assumed."""
    from app.core.database import async_session

    closes = _closes_with_streak(4)
    async with async_session() as db:
        explicit = await ma_streak(
            _ctx(db, {"600000": closes}), None, code="600000", frequency="1d",
            side="below", ma_period=5, hit_range=(1, 10),
        )
        omitted = await ma_streak(
            _ctx(db, {"600000": closes}), None, code="600000", frequency="1d",
            ma_period=5, hit_range=(1, 10),
        )

    # Omitting `side` must behave as `below`, so a row configured before the
    # parameter existed keeps working untouched.
    assert explicit["payload"]["streak"] == omitted["payload"]["streak"] == 4
    assert omitted["payload"]["side"] == "below"


async def test_a_close_exactly_on_the_average_counts_toward_either_side():
    """A flat series sits exactly on its own SMA, so every bar is a touch.

    This is the edge the comparison must stay strict for: `below` has always
    broken on `close > ma` rather than `>=`, so an equal bar extends the run.
    `above` mirrors it. The same bar therefore counts for both sides -- which is
    fine, because only one side is evaluated per run.
    """
    from app.core.database import async_session

    flat = [10.0] * 25  # SMA of a flat series equals the close on every bar
    async with async_session() as db:
        below = await ma_streak(
            _ctx(db, {"600000": flat}), None, code="600000", frequency="1d",
            side="below", ma_period=5, hit_range=(1, 100),
        )
        above = await ma_streak(
            _ctx(db, {"600000": flat}), None, code="600000", frequency="1d",
            side="above", ma_period=5, hit_range=(1, 100),
        )

    assert below["payload"]["streak"] == above["payload"]["streak"] > 0


async def test_unknown_side_raises_naming_the_accepted_values():
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValueError, match="`side` must be one of below/above"):
            await ma_streak(
                _ctx(db, {"600000": _closes_with_streak(3)}),
                None,
                code="600000",
                frequency="1d",
                side="sideways",
                ma_period=5,
            )


async def test_group_scan_with_above_side_aggregates_only_in_range():
    from app.core.database import async_session

    async with async_session() as db:
        gid = await _seed_group(db, ["600000", "600001", "600002"])
        series = {
            "600000": _closes_with_above_streak(3),   # in range
            "600001": _closes_with_above_streak(9),   # above hi
            "600002": _closes_with_above_streak(2),   # in range
        }
        result = await ma_streak(
            _ctx(db, series), None, frequency="1d", side="above",
            ma_period=5, hit_range=(1, 5), group_id=gid,
        )

    matched = {m["code"] for m in result["payload"]["matched"]}
    assert matched == {"600000", "600002"}
    assert result["payload"]["scanned"] == 3
    assert all(m["side"] == "above" for m in result["payload"]["matched"])


async def test_side_normalisation_treats_unset_forms_alike():
    """`params` is free-form JSON: the form drops a blank key, but the API can
    send an explicit null. Both mean "unset", and casing/whitespace should not
    decide whether a job runs."""
    from app.core.database import async_session

    flat = [10.0] * 25
    async with async_session() as db:
        async def run(**kw):
            r = await ma_streak(
                _ctx(db, {"600000": flat}), None, code="600000", frequency="1d",
                ma_period=5, hit_range=(1, 100), **kw,
            )
            return r["payload"]["side"]

        assert await run() == "below"                # key absent
        assert await run(side="") == "below"         # blank string
        assert await run(side=None) == "below"       # explicit null
        assert await run(side=" ABOVE ") == "above"  # padded / upper case
