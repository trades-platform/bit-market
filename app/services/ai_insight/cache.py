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
import contextvars
import functools
import threading

import pandas as pd

from app.services.screening.provider import MarketDataProvider

#: Bars fetched per ``(code, freq)``. Generous so any tool (MA60 angles, kline
#: tails) has enough history without per-tool refetching.
FETCH_BARS = 260

#: ``(tier, code, freq, depth)`` of an in-flight fetch; tier is ``window`` or ``deep``.
_Key = tuple[str, str, str, int]


class MarketDataCache:
    """Per-request cache wrapping :class:`MarketDataProvider.fetch`.

    Two tiers per ``(code, freq)``:

    * the *window* entry — exactly what a ``FETCH_BARS`` request returned. Callers that do not ask
      for more (every pre-existing tool) only ever see this entry, so their statistics never
      depend on which other tool ran first;
    * the *deep* entry — the longest frame any ``min_bars > FETCH_BARS`` request obtained, plus
      the deepest request already attempted (kept apart: an instrument without more history is
      not refetched on every call). A missing, empty or shorter response never replaces it.

    Every fetch runs as a shared task registered per ``(tier, code, freq, depth)``. A caller reuses
    a registered task covering its codes (a deep one only if at least as deep) and awaits it through
    :func:`asyncio.shield`, so a cancelled or timed-out caller never cancels a fetch another caller
    (or its own retry) is about to reuse. The task itself commits its valid results, removes its
    registration and has its exception consumed, so a failed fetch can simply be requested again.
    Registration and commit are synchronous (no ``await``), hence atomic on the event loop: no lock
    is held across the provider call, and fetches for different keys run concurrently. The task's
    done callback drops every registration of that task (by identity) and consumes its exception,
    whether or not it ever ran; lookups skip finished tasks.

    :meth:`aclose` ends the request: fetches not started yet are cancelled and their executor work
    never calls the provider; a provider call already running is not interrupted (its result is
    discarded). The cache refuses new fetches afterwards.
    """

    def __init__(self, provider: MarketDataProvider | None = None) -> None:
        self._provider = provider or MarketDataProvider()
        # Window tier: (code, freq) -> DataFrame, or None when the code produced no data.
        self._cache: dict[tuple[str, str], pd.DataFrame | None] = {}
        # Deep tier: (code, freq) -> (longest frame or None, deepest request attempted).
        self._deep: dict[tuple[str, str], tuple[pd.DataFrame | None, int]] = {}
        # In-flight fetches: (tier, code, freq, depth) -> the shared task fetching it.
        self._inflight: dict[_Key, asyncio.Task] = {}
        self._closed = False
        self._gate = threading.Lock()

    def _state(self) -> tuple[dict[tuple[str, str], tuple[pd.DataFrame | None, int]], dict[_Key, asyncio.Task]]:
        # Read lazily: some callers build the cache without __init__ and seed ``_cache`` directly.
        deep = self.__dict__.setdefault("_deep", {})
        inflight = self.__dict__.setdefault("_inflight", {})
        return deep, inflight

    def close(self) -> list[asyncio.Task]:
        """Refuse new fetches and cancel every registered one; returns the cancelled tasks. A
        provider call already running in a worker thread finishes on its own; one still queued
        never starts (see :meth:`_call`)."""
        with self.__dict__.setdefault("_gate", threading.Lock()):
            self._closed = True
        _, inflight = self._state()
        tasks = list({id(t): t for t in inflight.values()}.values())
        for task in tasks:
            task.cancel()
        return tasks

    async def aclose(self) -> None:
        """:meth:`close` and wait until the cancelled tasks have settled (no provider wait)."""
        tasks = self.close()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def get(
        self, codes: list[str], freq: str, min_bars: int = FETCH_BARS
    ) -> dict[str, pd.DataFrame | None]:
        """Return ``{code: DataFrame|None}`` for ``codes`` at ``freq``.

        With the default ``min_bars`` the result is the window entry, fetched once with
        ``FETCH_BARS`` exactly as before deep reads existed. A larger ``min_bars`` returns the
        longest frame held for the code (window or deep), fetching ``min_bars`` only when that
        depth has not been attempted yet and the window entry is shorter.
        """
        bars = int(min_bars)
        if bars <= FETCH_BARS:
            return await self._get_window(codes, freq)
        return await self._get_deep(codes, freq, bars)

    # ------------------------------------------------------------------ shared fetch tasks
    def _spawn(self, tier: str, codes: list[str], freq: str, depth: int) -> asyncio.Task:
        if self.__dict__.get("_closed"):
            raise RuntimeError("market data cache is closed")
        _, inflight = self._state()
        # With an eager task factory the task may already be done here; the done callback is then
        # scheduled after the registration below and still removes it.
        task = asyncio.get_running_loop().create_task(self._fetch(tier, codes, freq, depth))
        for code in codes:
            inflight[(tier, code, freq, depth)] = task
        task.add_done_callback(self._settled)
        return task

    def _settled(self, task: asyncio.Task) -> None:
        """Done callback: drop every registration of ``task`` and consume its exception, whether
        or not it ever ran -- waiters see it through ``shield``; none left means it is dropped,
        never logged as "exception was never retrieved"."""
        _, inflight = self._state()
        for key in [k for k, t in inflight.items() if t is task]:
            del inflight[key]
        if not task.cancelled():
            task.exception()

    def _call(self, codes: list[str], depth: int, freq: str):
        """Provider call in a worker thread, unless the cache was closed while it was queued."""
        with self.__dict__.setdefault("_gate", threading.Lock()):
            if self.__dict__.get("_closed"):
                raise asyncio.CancelledError
        return self._provider.fetch(codes, depth, freq)

    async def _fetch(self, tier: str, codes: list[str], freq: str, depth: int) -> None:
        deep, _ = self._state()
        call = functools.partial(contextvars.copy_context().run, self._call, codes, depth, freq)
        data, _ = await asyncio.get_running_loop().run_in_executor(None, call)
        if tier == "window":
            for code in codes:
                self._cache[(code, freq)] = data.get(code)
            return
        for code in codes:
            old, attempted = deep.get((code, freq), (None, 0))
            new = data.get(code)
            best = old
            if new is not None and not new.empty and (old is None or len(new) >= len(old)):
                best = new
            deep[(code, freq)] = (best, max(attempted, depth))

    async def _await_all(self, tasks: set[asyncio.Task]) -> None:
        for task in tasks:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # The shared task was cancelled (e.g. before it ever ran), not this caller: look
                # again -- the caller's loop respawns it (or the closed cache refuses).
                me = asyncio.current_task()
                if not task.cancelled() or (me is not None and me.cancelling()):
                    raise

    # ------------------------------------------------------------------ window tier
    async def _get_window(self, codes: list[str], freq: str) -> dict[str, pd.DataFrame | None]:
        _, inflight = self._state()
        while True:
            waits: set[asyncio.Task] = set()
            missing: list[str] = []
            for code in dict.fromkeys(codes):
                if (code, freq) in self._cache:
                    continue
                task = inflight.get(("window", code, freq, FETCH_BARS))
                if task is None or task.done():
                    missing.append(code)
                else:
                    waits.add(task)
            if missing:
                waits.add(self._spawn("window", missing, freq, FETCH_BARS))
            if not waits:
                return {code: self._cache[(code, freq)] for code in codes}
            await self._await_all(waits)

    # ------------------------------------------------------------------ deep tier
    def _deep_best(self, code: str, freq: str) -> pd.DataFrame | None:
        deep, _ = self._state()
        frames = [deep.get((code, freq), (None, 0))[0], self._cache.get((code, freq))]
        frames = [f for f in frames if f is not None and not f.empty]
        return max(frames, key=len) if frames else None

    def _deep_ready(self, code: str, freq: str, bars: int) -> bool:
        deep, _ = self._state()
        if deep.get((code, freq), (None, 0))[1] >= bars:
            return True
        window = self._cache.get((code, freq))
        return window is not None and len(window) >= bars

    def _deep_inflight(self, code: str, freq: str, bars: int) -> asyncio.Task | None:
        _, inflight = self._state()
        return next((t for (tier, c, f, depth), t in inflight.items()
                     if tier == "deep" and c == code and f == freq and depth >= bars
                     and not t.done()), None)

    async def _get_deep(self, codes: list[str], freq: str, bars: int) -> dict[str, pd.DataFrame | None]:
        while True:
            waits: set[asyncio.Task] = set()
            missing: list[str] = []
            for code in dict.fromkeys(codes):
                if self._deep_ready(code, freq, bars):
                    continue
                task = self._deep_inflight(code, freq, bars)
                if task is None:
                    missing.append(code)
                else:
                    waits.add(task)
            if missing:
                waits.add(self._spawn("deep", missing, freq, bars))
            if not waits:
                return {code: self._deep_best(code, freq) for code in codes}
            await self._await_all(waits)

