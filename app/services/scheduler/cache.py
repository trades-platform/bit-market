"""Process-level short-TTL kline cache for the scheduler.

Many per-code jobs over the same universe fire at the same clock second. A naive
implementation would refetch identical ``(code, frequency)`` klines once per job.
This cache collapses those into one backend fetch within a short TTL window. The
scheduler's internal pre-warmer (``app/scheduler/prewarm.py``) runs a few seconds
before each cluster of jobs and bulk-loads their klines here, so every dependent
job is then served from memory.

The cache satisfies the :class:`~app.services.scheduler.context.KlineAccessor`
protocol, so it is injected directly as ``JobContext.kline``.

It caches only what resolved. A code a backend omitted is re-asked for once and,
failing that, left out entirely, so the next reader fetches it rather than being
handed a remembered absence.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping

import pandas as pd

from app.services.screening.provider import MarketDataProvider

#: Default bars fetched per ``(code, frequency)`` when a job does not ask for a
#: specific depth. Generous so most indicators have enough history.
DEFAULT_BARS = 300
#: How long a cached frame stays fresh, in seconds. Short by design: the cache
#: only needs to span one cluster of co-firing jobs, not persist real history.
DEFAULT_TTL_SECONDS = 30.0
#: Extra attempts for codes a batch response omitted. One, not the daily sweep's
#: two: this cache spans one cluster of jobs, so it only has to survive a single
#: hiccup. A code missing from a second response is structurally missing, and is
#: then left uncached for the reader to try itself.
MAX_STRAGGLER_RETRIES = 1


class KlineCache:
    """Read-through ``(code, frequency)`` cache with a short freshness window."""

    def __init__(
        self,
        provider: MarketDataProvider | None = None,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
    ) -> None:
        self._provider = provider or MarketDataProvider()
        self._ttl = ttl_seconds
        # (code, market, freq) -> (inserted_monotonic, bars_requested, DataFrame)
        #
        # The market is part of the key because it selects the backend: the same
        # code fetched under one routing must not satisfy a read for another, or
        # whichever caller arrives first decides where the second one's data came
        # from.
        self._cache: dict[tuple[str, str | None, str], tuple[float, int, pd.DataFrame]] = {}
        self._lock = asyncio.Lock()

    def _is_fresh(self, key: tuple[str, str | None, str], bars: int, now: float) -> bool:
        entry = self._cache.get(key)
        if entry is None:
            return False
        inserted, cached_bars, _ = entry
        return (now - inserted) <= self._ttl and cached_bars >= bars

    async def fetch(
        self, code: str, freq: str, bars: int = DEFAULT_BARS, market: str | None = None
    ) -> pd.DataFrame | None:
        result = await self.fetch_many([code], freq, bars, {code: market})
        return result.get(code)

    async def fetch_many(
        self,
        codes: list[str],
        freq: str,
        bars: int = DEFAULT_BARS,
        markets: Mapping[str, str | None] | None = None,
    ) -> dict[str, pd.DataFrame | None]:
        if not codes:
            return {}
        markets = markets or {}
        async with self._lock:
            now = time.monotonic()
            missing = [
                c for c in codes if not self._is_fresh((c, markets.get(c), freq), bars, now)
            ]
            if missing:
                fetched = await self._fetch_with_retries(missing, freq, bars, markets)
                stamp = time.monotonic()
                # Only what resolved. A code the backend omitted is *not* recorded
                # as "no data": the backend does not say whether it dropped the
                # code or has none for it, and remembering the wrong one of those
                # silently removes a real instrument from the job that reads next
                # -- the pre-warmer runs seconds before a cluster fires, so that
                # read is the code's only other chance. Re-fetching a genuinely
                # dataless code costs a request per reader inside one 30s window;
                # a suppressed instrument costs an alert, and says nothing.
                for code, df in fetched.items():
                    self._cache[(code, markets.get(code), freq)] = (stamp, bars, df)
            # A requested code may have no entry at all now, so this cannot index
            # the cache: doing so would turn a missing quote into a KeyError in
            # the middle of a job run.
            out: dict[str, pd.DataFrame | None] = {}
            for code in codes:
                entry = self._cache.get((code, markets.get(code), freq))
                out[code] = entry[2] if entry is not None else None
            return out

    async def _fetch_with_retries(
        self,
        codes: list[str],
        freq: str,
        bars: int,
        markets: Mapping[str, str | None],
    ) -> dict[str, pd.DataFrame]:
        """Fetch *codes*, re-asking for the ones a response omitted.

        Backends drop codes from an otherwise-ok response under load. Re-asking
        for just the shortfall keeps the batch shape -- one extra request for the
        misses, not one request per code -- and is the same answer
        ``cache_a_share_klines`` reached for its own sweep.

        No sleep between attempts, deliberately. The provider admits every
        request through the process-wide sliding-window limiter, so when the
        budget is why a code was dropped the limiter already delays the retry by
        exactly as long as the budget requires. A fixed backoff would be a second
        guess at that -- and this runs under ``fetch_many``'s lock, where a sleep
        stalls every other job's read during the seconds a cluster is firing.
        """
        resolved: dict[str, pd.DataFrame] = {}
        pending = list(codes)
        for attempt in range(MAX_STRAGGLER_RETRIES + 1):
            data, skipped = await asyncio.to_thread(
                self._provider.fetch,
                pending,
                bars,
                freq,
                markets={c: m for c, m in markets.items() if m} or None,
            )
            resolved.update(data)
            if not skipped or attempt >= MAX_STRAGGLER_RETRIES:
                break
            pending = skipped
        return resolved

    async def warm(
        self,
        codes: list[str],
        freq: str,
        bars: int = DEFAULT_BARS,
        markets: Mapping[str, str | None] | None = None,
    ) -> int:
        """Bulk-load ``codes`` into the cache; return how many resolved with data."""
        data = await self.fetch_many(codes, freq, bars, markets)
        return sum(1 for df in data.values() if df is not None)
