"""A scheduled job's kline read reaches the backend that serves its instrument.

`MarketDataProvider.fetch`'s `markets` mapping selects the backend per code. The
shared kline accessor never passed it, so futures, 板块 and overseas universes
went to the default backend, came back empty, and were reported as "nothing
matched" — a scan that never scanned, with nothing to show it.

These assert on the market that reaches the provider. They cannot assert that
real bars come back: `tests/conftest.py` refuses outbound network on purpose, so
the boundary this change owns is the only one a test can hold.
"""

import pandas as pd
import pytest
from sqlalchemy import delete

from app.crud import instrument as instrument_crud
from app.crud.user import create_user
from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType
from app.models.user import User
from app.services.scheduler.cache import KlineCache
from app.services.scheduler.universe import resolve_universe


class _Recording:
    """Records the `markets` mapping each fetch was routed with."""

    def __init__(self) -> None:
        self.markets: list[dict[str, str] | None] = []

    def fetch(self, codes, bars, freq, *, markets=None):
        self.markets.append(markets)
        return {c: pd.DataFrame({"close": [1.0]}) for c in codes}, []


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(InstrumentGroupLink))
        await db.execute(delete(Instrument))
        await db.execute(delete(User))
        await db.commit()


async def _seed(*rows: tuple[InstrumentType, str, str | None]) -> None:
    """Catalogue ``(type, code, market)`` rows.

    Not grouped: a group is typed, so a mixed-type universe can only be targeted
    as an explicit ``codes`` list — which is a shape jobs accept.
    """
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "routing_user", "pw12345678")
        for type_value, code, market in rows:
            row = await instrument_crud.create_instrument(
                db, user.id, type_value, code, code
            )
            row.market = market
        await db.commit()


async def _markets_of(*rows: tuple[InstrumentType, str, str | None]) -> dict[str, str | None]:
    from app.core.database import async_session

    codes = [{"type": t.value, "code": c} for t, c, _ in rows]
    async with async_session() as db:
        universe = await resolve_universe(db, codes=codes)
    return {m.code: m.market for m in universe}


async def test_a_futures_universe_carries_each_contract_s_domain():
    """The index, continuous and dated contracts are different nanhua domains;
    `keep_pair` narrows a universe to the index one, so target them explicitly."""
    rows = (
        (InstrumentType.FUTURES, "AU8888", None),
        (InstrumentType.FUTURES, "CU8888", None),
    )
    await _seed(*rows)
    assert await _markets_of(*rows) == {
        "AU8888": "cn_future_index",
        "CU8888": "cn_future_index",
    }


async def test_an_overseas_universe_pins_no_source():
    """`hk_stock` / `us_stock` name themselves so the provider declines to pin a
    source and lets core-data route the code; pinning the default yields "does
    not support domain" and an empty screen."""
    rows = (
        (InstrumentType.HK_STOCK, "00700", None),
        (InstrumentType.US_STOCK, "AAPL", None),
    )
    await _seed(*rows)
    assert await _markets_of(*rows) == {"00700": "hk_stock", "AAPL": "us_stock"}


async def test_a_sector_universe_carries_its_recorded_domain():
    """A board's domain cannot be derived from its type and code, so the sync
    records it; this is the only market read off the row."""
    rows = ((InstrumentType.SECTOR, "880301", "cn_sw_l1"),)
    await _seed(*rows)
    assert await _markets_of(*rows) == {"880301": "cn_sw_l1"}


async def test_a_default_market_universe_is_unchanged():
    rows = (
        (InstrumentType.CN_STOCK, "600000", None),
        (InstrumentType.ETF, "510300", None),
    )
    await _seed(*rows)
    assert await _markets_of(*rows) == {"600000": None, "510300": None}


async def test_a_mixed_universe_routes_each_member_in_one_call():
    """One fetch carries several routings; grouping is the provider's job."""
    rows = (
        (InstrumentType.FUTURES, "AU8888", None),
        (InstrumentType.ETF, "510300", None),
        (InstrumentType.HK_STOCK, "00700", None),
    )
    await _seed(*rows)
    markets = await _markets_of(*rows)

    backend = _Recording()
    cache = KlineCache(provider=backend)
    await cache.warm(sorted(markets), "1d", 100, markets)

    assert len(backend.markets) == 1
    # Codes on the default backend are simply absent from the mapping, which the
    # provider already reads as "no routing hint".
    assert backend.markets[0] == {"AU8888": "cn_future_index", "00700": "hk_stock"}


async def test_the_same_code_under_two_markets_is_fetched_twice():
    """A frame fetched from one backend must not satisfy a read routed to another,
    or whichever caller arrives first decides where the second one's data came
    from."""
    backend = _Recording()
    cache = KlineCache(provider=backend)

    await cache.fetch("AAPL", "1d", 100, market="us_stock")
    await cache.fetch("AAPL", "1d", 100, market=None)

    assert len(backend.markets) == 2


async def test_a_read_repeated_under_one_market_is_served_from_cache():
    backend = _Recording()
    cache = KlineCache(provider=backend)

    await cache.fetch("AU8888", "1d", 100, market="cn_future_index")
    await cache.fetch("AU8888", "1d", 100, market="cn_future_index")

    assert len(backend.markets) == 1
