"""Process-level short-TTL kline cache for the scheduler.

Many per-code jobs over the same universe fire at the same clock second. A naive
implementation would refetch identical ``(code, frequency)`` klines once per job.
This cache collapses those into one backend fetch within a short TTL window. The
scheduler's internal pre-warmer (``app/scheduler/prewarm.py``) runs a few seconds
before each cluster of jobs and bulk-loads their klines here, so every dependent
job is then served from memory.

The cache satisfies the :class:`~app.services.scheduler.context.KlineAccessor`
protocol, so it is injected directly as ``JobContext.kline``.
"""

from __future__ import annotations

import asyncio
import time

import pandas as pd

from app.services.screening.provider import MarketDataProvider

#: Default bars fetched per ``(code, frequency)`` when a job does not ask for a
#: specific depth. Generous so most indicators have enough history.
DEFAULT_BARS = 300
#: How long a cached frame stays fresh, in seconds. Short by design: the cache
#: only needs to span one cluster of co-firing jobs, not persist real history.
DEFAULT_TTL_SECONDS = 30.0


class KlineCache:
    """Read-through ``(code, frequency)`` cache with a short freshness window."""

    def __init__(
        self,
        provider: MarketDataProvider | None = None,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
    ) -> None:
        self._provider = provider or MarketDataProvider()
        self._ttl = ttl_seconds
        # (code, freq) -> (inserted_monotonic, bars_requested, DataFrame|None)
        self._cache: dict[tuple[str, str], tuple[float, int, pd.DataFrame | None]] = {}
        self._lock = asyncio.Lock()

    def _is_fresh(self, key: tuple[str, str], bars: int, now: float) -> bool:
        entry = self._cache.get(key)
        if entry is None:
            return False
        inserted, cached_bars, _ = entry
        return (now - inserted) <= self._ttl and cached_bars >= bars

    async def fetch(
        self, code: str, freq: str, bars: int = DEFAULT_BARS
    ) -> pd.DataFrame | None:
        result = await self.fetch_many([code], freq, bars)
        return result.get(code)

    async def fetch_many(
        self, codes: list[str], freq: str, bars: int = DEFAULT_BARS
    ) -> dict[str, pd.DataFrame | None]:
        if not codes:
            return {}
        async with self._lock:
            now = time.monotonic()
            missing = [c for c in codes if not self._is_fresh((c, freq), bars, now)]
            if missing:
                data, _ = await asyncio.to_thread(
                    self._provider.fetch, missing, bars, freq
                )
                stamp = time.monotonic()
                for code in missing:
                    self._cache[(code, freq)] = (stamp, bars, data.get(code))
            return {code: self._cache[(code, freq)][2] for code in codes}

    async def warm(
        self, codes: list[str], freq: str, bars: int = DEFAULT_BARS
    ) -> int:
        """Bulk-load ``codes`` into the cache; return how many resolved with data."""
        data = await self.fetch_many(codes, freq, bars)
        return sum(1 for df in data.values() if df is not None)
