"""Tests for the scheduler's process kline cache: what it retries, what it forgets.

The cache serves a pre-warmed batch to jobs that then read **one code at a time**,
seconds later. That shape is why a remembered miss is expensive: the per-code read
is a dropped code's only other chance, and handing it a cached ``None`` removes the
instrument from the run without anything saying so.
"""

import pandas as pd

from app.services.scheduler.cache import KlineCache


def _frame() -> pd.DataFrame:
    return pd.DataFrame({"close": [1.0, 2.0]})


class _Backend:
    """Records every call; omits ``drop`` codes on the first ``fail_times`` calls.

    Mirrors ``MarketDataProvider.fetch``'s contract: ``(data, skipped)`` where
    ``skipped`` is the requested codes that resolved with nothing.
    """

    def __init__(self, drop: set[str] | None = None, fail_times: int = 10**6) -> None:
        self.drop = drop or set()
        self.fail_times = fail_times
        self.calls: list[list[str]] = []
        self.markets: list[dict[str, str] | None] = []

    def fetch(self, codes, bars, freq, *, markets=None):
        self.calls.append(list(codes))
        self.markets.append(markets)
        dropped = self.drop if len(self.calls) <= self.fail_times else set()
        data = {c: _frame() for c in codes if c not in dropped}
        return data, [c for c in codes if c not in data]


async def test_a_fully_resolved_batch_costs_one_request():
    backend = _Backend()
    cache = KlineCache(provider=backend)

    got = await cache.fetch_many(["A", "B", "C"], "1d", 100)

    assert set(got) == {"A", "B", "C"}
    assert all(df is not None for df in got.values())
    assert backend.calls == [["A", "B", "C"]]


async def test_a_dropped_code_is_re_asked_for_on_its_own():
    """The retry carries only the shortfall, not the whole batch again."""
    backend = _Backend(drop={"B"}, fail_times=1)
    cache = KlineCache(provider=backend)

    got = await cache.fetch_many(["A", "B", "C"], "1d", 100)

    assert got["B"] is not None
    assert backend.calls == [["A", "B", "C"], ["B"]]


async def test_retries_are_bounded():
    """A backend that never returns the code must not be asked forever."""
    backend = _Backend(drop={"B"})
    cache = KlineCache(provider=backend)

    got = await cache.fetch_many(["A", "B"], "1d", 100)

    assert got["B"] is None
    assert backend.calls == [["A", "B"], ["B"]]


async def test_a_code_that_resolved_to_nothing_is_fetched_again():
    """The point of the change: no instrument is suppressed by a remembered miss."""
    backend = _Backend(drop={"B"})
    cache = KlineCache(provider=backend)

    await cache.fetch_many(["A", "B"], "1d", 100)
    before = len(backend.calls)
    await cache.fetch("B", "1d", 100)

    assert len(backend.calls) > before


async def test_a_resolved_code_is_served_from_cache():
    backend = _Backend()
    cache = KlineCache(provider=backend)

    await cache.fetch_many(["A"], "1d", 100)
    got = await cache.fetch("A", "1d", 100)

    assert got is not None
    assert backend.calls == [["A"]]


async def test_a_mixed_read_returns_none_for_the_unresolved_without_raising():
    """`fetch_many` used to index the cache for every requested code; with misses
    uncached that raises, turning a missing quote into a crashed job run."""
    backend = _Backend(drop={"B"})
    cache = KlineCache(provider=backend)

    got = await cache.fetch_many(["A", "B"], "1d", 100)

    assert got["A"] is not None
    assert got["B"] is None


async def test_warm_reports_how_many_resolved():
    backend = _Backend(drop={"B"})
    cache = KlineCache(provider=backend)

    assert await cache.warm(["A", "B", "C"], "1d", 100) == 2
