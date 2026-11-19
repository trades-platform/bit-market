"""Tests for the internal kline pre-warmer: derive upcoming codes by frequency."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import structlog
from sqlalchemy import delete

from app.crud import group as group_crud
from app.crud import instrument as instrument_crud
from app.crud.user import create_user
from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType
from app.models.scheduled_job import ScheduledJob
from app.models.user import User
from app.scheduler.prewarm import KlinePrewarmer

TZ = ZoneInfo("Asia/Shanghai")
# A fixed Monday so weekday-restricted triggers fire deterministically.
NOW = datetime(2025, 1, 6, 9, 0, 0, tzinfo=TZ)


class _FakeCache:
    """Captures ``warm`` calls instead of fetching."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str, int]] = []
        #: The routing each warm carried, so a test can assert on it.
        self.markets: list[dict[str, str | None]] = []

    async def warm(self, codes, freq, bars, markets=None) -> int:
        self.calls.append((codes, freq, bars))
        self.markets.append(dict(markets or {}))
        return len(codes)


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(ScheduledJob))
        await db.execute(delete(InstrumentGroupLink))
        await db.execute(delete(Instrument))
        await db.execute(delete(User))
        await db.commit()


async def _seed_group(name: str, codes: list[str]) -> int:
    """Catalogue *codes* as A-shares, put them in a group, return the group id."""
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, f"prewarm_{name}", "pw12345678")
        group = await group_crud.create_group(db, user.id, name, InstrumentType.CN_STOCK)
        for code in codes:
            row = await instrument_crud.create_instrument(
                db, user.id, InstrumentType.CN_STOCK, code, code
            )
            await group_crud.add_instrument_to_group(db, user.id, group, row.id)
        return group.id


async def _seed_catalogue(codes: list[str]) -> None:
    """Catalogue *codes* as A-shares belonging to no group."""
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "prewarm_catalogue", "pw12345678")
        for code in codes:
            await instrument_crud.create_instrument(
                db, user.id, InstrumentType.CN_STOCK, code, code
            )


async def _add(**overrides) -> None:
    from app.core.database import async_session

    defaults = dict(
        name="T",
        job_name="ma_streak",
        code="AAA",
        frequency="1d",
        trigger_kind="fixed_time",
        trigger_params={"time": "09:00:20"},
        params={},
        channels=["log"],
        enabled=True,
    )
    defaults.update(overrides)
    async with async_session() as db:
        db.add(ScheduledJob(**defaults))
        await db.commit()


async def test_upcoming_groups_codes_by_frequency():
    # Fires at 09:00:20 (within 35s horizon).
    await _add(code="AAA", frequency="1d", trigger_params={"time": "09:00:20"})
    # Another near job on a different frequency.
    await _add(code="BBB", frequency="5m", trigger_params={"time": "09:00:30"})
    # Same frequency as AAA, also near -> grouped together.
    await _add(code="CCC", frequency="1d", trigger_params={"time": "09:00:10"})
    # Far in the future (09:30) -> excluded.
    await _add(code="DDD", frequency="1d", trigger_params={"time": "09:30:00"})
    # Names no bounded target (no code, no codes, no group) -> excluded.
    await _add(code=None, frequency="1d", trigger_params={"time": "09:00:15"})

    prewarmer = KlinePrewarmer(_FakeCache())
    by_freq = await prewarmer.upcoming(now=NOW)

    assert {f: {c for c, _ in pairs} for f, pairs in by_freq.items()} == {"1d": {"AAA", "CCC"}, "5m": {"BBB"}}


async def test_run_warms_each_frequency_once():
    await _add(code="AAA", frequency="1d", trigger_params={"time": "09:00:20"})
    await _add(code="CCC", frequency="1d", trigger_params={"time": "09:00:25"})
    await _add(code="BBB", frequency="5m", trigger_params={"time": "09:00:30"})

    cache = _FakeCache()
    prewarmer = KlinePrewarmer(cache, bars=120)
    await prewarmer.run(now=NOW)

    by_freq = {freq: (codes, bars) for codes, freq, bars in cache.calls}
    assert by_freq["1d"] == (["AAA", "CCC"], 120)
    assert by_freq["5m"] == (["BBB"], 120)


async def test_disabled_job_excluded():
    await _add(code="AAA", frequency="1d", trigger_params={"time": "09:00:20"}, enabled=False)
    prewarmer = KlinePrewarmer(_FakeCache())
    assert await prewarmer.upcoming(now=NOW) == {}


async def test_bad_trigger_skipped():
    await _add(code="AAA", frequency="1d", trigger_params={"time": "99:99"})
    await _add(code="BBB", frequency="1d", trigger_params={"time": "09:00:20"})
    prewarmer = KlinePrewarmer(_FakeCache())
    assert {f: {c for c, _ in pairs} for f, pairs in (await prewarmer.upcoming(now=NOW)).items()} == {"1d": {"BBB"}}


# --- universes beyond a single code ------------------------------------------
#
# `ma_streak` / `boll_band_touch` -- the only jobs that read the cache this warms
# -- are normally configured against a group, leaving `code` NULL. Warming only
# single-code rows left the mechanism matching nothing.


async def test_group_job_warms_its_members():
    gid = await _seed_group("watch", ["600000", "600519"])
    await _add(
        code=None, frequency="1d", trigger_params={"time": "09:00:20"},
        params={"group_id": gid},
    )
    prewarmer = KlinePrewarmer(_FakeCache())
    assert {f: {c for c, _ in pairs} for f, pairs in (await prewarmer.upcoming(now=NOW)).items()} == {"1d": {"600000", "600519"}}


async def test_explicit_codes_job_warms_its_list():
    await _add(
        code=None, frequency="2h", trigger_params={"time": "09:00:20"},
        params={"codes": [{"type": "cn_stock", "code": "600000"}]},
    )
    prewarmer = KlinePrewarmer(_FakeCache())
    assert {f: {c for c, _ in pairs} for f, pairs in (await prewarmer.upcoming(now=NOW)).items()} == {"2h": {"600000"}}


async def test_scope_type_job_warms_nothing():
    """A type is not an operator-sized target: it grows as instruments are
    imported, and warming it every tick would spend the shared request budget on
    a whole universe."""
    await _seed_catalogue(["600000", "600519", "000001"])
    await _add(
        code=None, frequency="1d", trigger_params={"time": "09:00:20"},
        params={"scope_type": "cn_stock"},
    )
    prewarmer = KlinePrewarmer(_FakeCache())
    assert await prewarmer.upcoming(now=NOW) == {}


async def test_untargeted_job_does_not_resolve_the_whole_catalogue():
    """`resolve_universe` with no targeting argument returns *every* instrument
    by design, so an untargeted row must be skipped before it is called. The
    catalogue is seeded so that taking the full-sweep path shows up here."""
    await _seed_catalogue(["600000", "600519", "000001"])
    await _add(code=None, frequency="1d", trigger_params={"time": "09:00:20"}, params={})
    prewarmer = KlinePrewarmer(_FakeCache())
    assert await prewarmer.upcoming(now=NOW) == {}


async def test_group_wins_over_scope_type():
    gid = await _seed_group("watch", ["600000"])
    await _seed_catalogue(["600519", "000001"])
    await _add(
        code=None, frequency="1d", trigger_params={"time": "09:00:20"},
        params={"group_id": gid, "scope_type": "cn_stock"},
    )
    prewarmer = KlinePrewarmer(_FakeCache())
    assert {f: {c for c, _ in pairs} for f, pairs in (await prewarmer.upcoming(now=NOW)).items()} == {"1d": {"600000"}}


async def test_overlapping_universes_on_one_frequency_are_fetched_once():
    gid = await _seed_group("watch", ["600000", "600519"])
    await _add(
        code=None, frequency="1d", trigger_params={"time": "09:00:20"},
        params={"group_id": gid},
    )
    await _add(code="600519", frequency="1d", trigger_params={"time": "09:00:25"})

    cache = _FakeCache()
    await KlinePrewarmer(cache).run(now=NOW)

    (codes, freq, _bars) = cache.calls[0]
    assert len(cache.calls) == 1
    assert freq == "1d"
    assert codes == ["600000", "600519"]


async def test_empty_group_warms_nothing_and_leaves_the_tick_intact():
    await _add(
        code=None, frequency="1d", trigger_params={"time": "09:00:20"},
        params={"group_id": 9999},
    )
    await _add(code="AAA", frequency="1d", trigger_params={"time": "09:00:25"})
    prewarmer = KlinePrewarmer(_FakeCache())
    assert {f: {c for c, _ in pairs} for f, pairs in (await prewarmer.upcoming(now=NOW)).items()} == {"1d": {"AAA"}}


async def test_a_frequency_whose_only_job_resolves_to_nothing_is_dropped():
    """A resolved-but-empty universe must not leave the frequency behind as an
    empty set: `run` would then ask the backend to fetch no codes at all."""
    await _add(
        code=None, frequency="1d", trigger_params={"time": "09:00:20"},
        params={"group_id": 9999},
    )

    cache = _FakeCache()
    prewarmer = KlinePrewarmer(cache)
    assert await prewarmer.upcoming(now=NOW) == {}
    await prewarmer.run(now=NOW)
    assert cache.calls == []


async def test_a_tick_with_nothing_to_warm_says_nothing():
    """The done line is the only evidence this mechanism produces -- it writes no
    `job_runs` row -- so it has to carry news. A tick where no job was due has
    none."""
    await _add(code="AAA", frequency="1d", trigger_params={"time": "09:30:00"})

    with structlog.testing.capture_logs() as cap:
        await KlinePrewarmer(_FakeCache()).run(now=NOW)
    assert [e for e in cap if e["event"] == "scheduler.prewarm.done"] == []


async def test_a_warm_is_reported_at_info_with_how_much_it_covered():
    """At `info`, not `debug`: the default `log_level` is INFO, so a debug line is
    never printed and the mechanism has no evidence at all in production."""
    gid = await _seed_group("watch", ["600000", "600519"])
    await _add(
        code=None, frequency="1d", trigger_params={"time": "09:00:20"},
        params={"group_id": gid},
    )

    with structlog.testing.capture_logs() as cap:
        await KlinePrewarmer(_FakeCache()).run(now=NOW)
    (done,) = [e for e in cap if e["event"] == "scheduler.prewarm.done"]
    assert done["log_level"] == "info"
    assert (done["frequencies"], done["codes"], done["warmed"]) == (1, 2, 2)


async def test_a_warm_that_resolved_codes_but_got_no_data_is_reported():
    """The loudest case, not the quietest: a futures universe resolves members
    and returns nothing for all of them, because the shared accessor passes no
    market routing. Gating the line on success would hide precisely that."""
    gid = await _seed_group("watch", ["600000", "600519"])
    await _add(
        code=None, frequency="1d", trigger_params={"time": "09:00:20"},
        params={"group_id": gid},
    )

    class _NoDataCache:
        async def warm(self, codes, freq, bars, markets=None):
            return 0

    with structlog.testing.capture_logs() as cap:
        await KlinePrewarmer(_NoDataCache()).run(now=NOW)
    (done,) = [e for e in cap if e["event"] == "scheduler.prewarm.done"]
    assert (done["codes"], done["warmed"]) == (2, 0)


async def test_one_code_under_two_routings_is_warmed_under_each():
    """Two jobs can resolve one code to different backends -- an explicit `codes`
    list names the type, and the same code can exist under two. De-duplicating on
    the code alone would let one job's routing replace the other's, leaving that
    job's read unwarmed."""
    await _add(
        code=None, frequency="1d", trigger_params={"time": "09:00:20"},
        params={"codes": [{"type": "us_stock", "code": "AAPL"}]},
    )
    await _add(
        code=None, frequency="1d", trigger_params={"time": "09:00:25"},
        params={"codes": [{"type": "cn_stock", "code": "AAPL"}]},
    )

    cache = _FakeCache()
    await KlinePrewarmer(cache).run(now=NOW)

    routings = {m for call in cache.markets for m in call.values()}
    assert routings == {None, "us_stock"}


async def test_trend_insight_brief_is_not_warmed():
    """It reads deeper than the warm depth and caps its universe after resolving it, so
    warming would fetch twice (or for a run that then refuses); it fetches on its own."""
    gid = await _seed_group("trend", ["600000"])
    await _add(job_name="trend_insight_brief", code=None, params={"group_id": gid})
    await _add(job_name="trend_insight_brief", code="600519")
    cache = _FakeCache()
    prewarmer = KlinePrewarmer(cache)
    assert await prewarmer.upcoming(now=NOW) == {}
    await prewarmer.run(now=NOW)
    assert cache.calls == []
