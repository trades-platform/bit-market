"""Tests for below_ma_streak universe (group) monitoring and single-code parity."""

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
from app.services.scheduler.jobs.below_ma_streak import below_ma_streak


def _closes_with_streak(streak: int, *, lead: int = 20) -> list[float]:
    """Close series whose trailing below-SMA streak is exactly ``streak``."""
    rising = [50.0 + i for i in range(lead)]
    low = [1.0] * streak
    return rising + low


class _FakeKline:
    """Serves a preset close series per code."""

    def __init__(self, series: dict[str, list[float]]) -> None:
        self._series = series

    async def fetch(self, code, freq, bars=300):
        closes = self._series.get(code)
        if closes is None:
            return None
        return pd.DataFrame({"close": closes})

    async def fetch_many(self, codes, freq, bars=300):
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
        result = await below_ma_streak(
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
        result = await below_ma_streak(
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
        result = await below_ma_streak(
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
        group_result = await below_ma_streak(
            _ctx(db, {"600000": _closes_with_streak(3)}),
            None,
            frequency="1d",
            ma_period=5,
            hit_range=(1, 10),
            group_id=gid,
        )
        single_result = await below_ma_streak(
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
            await below_ma_streak(_ctx(db, {}), None, frequency="1d", ma_period=5)


async def test_both_code_and_group_raises():
    from app.core.database import async_session

    async with async_session() as db:
        gid = await _seed_group(db, ["600000"])
        with pytest.raises(ValueError, match="not both"):
            await below_ma_streak(
                _ctx(db, {"600000": _closes_with_streak(3)}),
                None,
                code="600000",
                frequency="1d",
                ma_period=5,
                group_id=gid,
            )
