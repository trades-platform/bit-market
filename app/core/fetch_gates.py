"""Cross-request concurrency gates for data-source fetches.

The gates live outside the API/service layers so that every path hitting a
backend with one shared connection shares one cap: the chart endpoints' OHLC
fetches and the RS service's benchmark/stock frame fetches both go through
``nanhua_fetch_gate`` — a futures chart's RS computation must not slip past
the cap that throttles its own OHLC fetch (the chart page fires several
interval requests in parallel).
"""

from __future__ import annotations

import threading
from functools import lru_cache


@lru_cache(maxsize=1)
def nanhua_fetch_gate() -> threading.Semaphore:
    """Per-process cap on concurrent nanhua fetches (see settings docstring).

    Built once from settings. Chart payload handlers run in Starlette's
    threadpool, so a plain ``threading`` semaphore is the right primitive to
    throttle the multi-interval fan-out before it saturates nanhua's single
    WebSocket.
    """
    from app.core.config import get_settings

    limit = max(1, get_settings().nanhua_max_concurrent_fetches)
    return threading.Semaphore(limit)
