"""Request-scoped market-data access for AI insight tools.

All market-data fetching funnels through :class:`MarketDataCache` rather than
tools calling :class:`MarketDataProvider` directly. Within a single analysis
request each ``(code, freq)`` is fetched at most once and reused across every
tool invocation. The cache lives only for the duration of one request.

Isolating data access here also provides a single seam where a future
cross-request, TTL-bound persistent layer (e.g. a disk cache) could be slotted in
beneath the per-request cache without touching tool or loop code.
"""

from __future__ import annotations

import asyncio

import pandas as pd

from app.services.screening.provider import MarketDataProvider

#: Bars fetched per ``(code, freq)``. Generous so any tool (MA60 angles, kline
#: tails) has enough history without per-tool refetching.
FETCH_BARS = 260


class MarketDataCache:
    """Per-request cache wrapping :class:`MarketDataProvider.fetch`."""

    def __init__(self, provider: MarketDataProvider | None = None) -> None:
        self._provider = provider or MarketDataProvider()
        # (code, freq) -> DataFrame, or None when the code produced no data.
        self._cache: dict[tuple[str, str], pd.DataFrame | None] = {}

    async def get(self, codes: list[str], freq: str) -> dict[str, pd.DataFrame | None]:
        """Return ``{code: DataFrame|None}`` for ``codes`` at ``freq``.

        Codes already cached for this ``freq`` are served from memory; only the
        missing ones are fetched (once, off the event loop).
        """
        missing = [c for c in codes if (c, freq) not in self._cache]
        if missing:
            data, _ = await asyncio.to_thread(
                self._provider.fetch, missing, FETCH_BARS, freq
            )
            for code in missing:
                self._cache[(code, freq)] = data.get(code)
        return {code: self._cache[(code, freq)] for code in codes}
