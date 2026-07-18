"""Screening provider: chunk count, per-source rate-limiting, tdx fallback."""

from __future__ import annotations

import threading
import time

import pandas as pd

from app.core.rate_limit import RateLimiter, RateLimiterRegistry, SlidingWindowRateLimiter
from app.services.screening.provider import MarketDataProvider


def _frame(code: str) -> pd.DataFrame:
    return pd.DataFrame(
        {"open": [1.0], "high": [2.0], "low": [0.0], "close": [1.0], "volume": [10]}
    )


class _RecordingLimiter:
    """Wraps a real limiter, recording admission times to observe pacing."""

    def __init__(self, inner: SlidingWindowRateLimiter) -> None:
        self._inner = inner
        self.admits: list[float] = []
        self._lock = threading.Lock()

    def acquire(self) -> None:
        self._inner.acquire()
        with self._lock:
            self.admits.append(time.monotonic())


def _registry_with_tickflow(limiter: RateLimiter) -> RateLimiterRegistry:
    """A fresh registry with *limiter* bound to the tickflow source only."""
    reg = RateLimiterRegistry()
    reg.register("tickflow", lambda: limiter)
    return reg


def test_chunk_size_controls_request_count_and_limiter_paces() -> None:
    """500 codes at chunk=50 -> 10 tickflow requests; the limiter bounds their rate."""
    calls: list[tuple[list[str], str | None]] = []
    lock = threading.Lock()

    def fake_fetch(codes, *, freq, start, adjust, source, market=None):  # type: ignore[no-untyped-def]
        with lock:
            calls.append((list(codes), source))
        return {c: _frame(c) for c in codes}

    cap, window = 4, 0.5
    rec = _RecordingLimiter(SlidingWindowRateLimiter(max_calls=cap, window=window))
    provider = MarketDataProvider(
        source="tickflow",
        fetch=fake_fetch,
        chunk_size=50,
        max_workers=8,
        rate_limiters=_registry_with_tickflow(rec),
    )
    codes = [f"{i:06d}" for i in range(500)]

    start = time.monotonic()
    data, skipped = provider.fetch(codes, min_bars=1)
    elapsed = time.monotonic() - start

    assert set(data) == set(codes)
    assert skipped == []
    assert len(calls) == 10  # ceil(500/50)
    assert all(len(c) == 50 for c, _ in calls)
    assert all(s == "tickflow" for _, s in calls)
    # The limiter was consulted once per request and paced 10 admissions at cap=4.
    assert len(rec.admits) == 10
    assert elapsed >= 2 * window - 0.15  # at least two window-waits


def test_rate_limiter_does_not_change_results() -> None:
    """An always-admit limiter yields identical results to no limiter at all."""

    def fake_fetch(codes, *, freq, start, adjust, source, market=None):  # type: ignore[no-untyped-def]
        return {c: _frame(c) for c in codes}

    codes = [f"{i:06d}" for i in range(30)]
    p_none = MarketDataProvider(  # empty registry -> no gating
        source="tickflow", fetch=fake_fetch, rate_limiters=RateLimiterRegistry()
    )
    p_lim_reg = RateLimiterRegistry()
    p_lim_reg.register("tickflow", lambda: SlidingWindowRateLimiter(max_calls=10**6, window=60.0))
    p_lim = MarketDataProvider(source="tickflow", fetch=fake_fetch, rate_limiters=p_lim_reg)
    d1, s1 = p_none.fetch(codes, min_bars=1)
    d2, s2 = p_lim.fetch(codes, min_bars=1)

    assert set(d1) == set(d2) == set(codes)
    assert s1 == s2 == []


def test_unregistered_sources_run_ungated() -> None:
    """A backend with no registered limiter is fetched without any gating."""
    calls: list[str] = []

    def fake_fetch(codes, *, freq, start, adjust, source, market=None):  # type: ignore[no-untyped-def]
        calls.append(source or "auto")
        return {c: _frame(c) for c in codes}

    provider = MarketDataProvider(  # empty registry -> nothing gated
        source="nanhua", fetch=fake_fetch, rate_limiters=RateLimiterRegistry()
    )
    data, skipped = provider.fetch(["CL", "GC"], min_bars=1)
    assert set(data) == {"CL", "GC"}
    assert skipped == []
    assert calls and all(c == "nanhua" for c in calls)


def test_tdx_fallback_recovers_unserved_codes_without_being_rate_gated() -> None:
    """A code the primary returns empty is recovered via tdx fallback.

    The registry gates only registered sources (tickflow here); the tdx fallback,
    not registered, is never paced/blocked by it.
    """
    served_by_primary = {"000001", "000003"}  # 000002 genuinely unserved by tickflow
    tickflow_calls: list[list[str]] = []
    tdx_calls: list[list[str]] = []
    lock = threading.Lock()
    ticks = {"count": 0}

    class _Counter:
        def acquire(self) -> None:
            ticks["count"] += 1

    def fake_fetch(codes, *, freq, start, adjust, source, market=None):  # type: ignore[no-untyped-def]
        with lock:
            if source == "tdx":
                tdx_calls.append(list(codes))
                return {c: _frame(c) for c in codes}  # tdx serves everything thrown at it
            tickflow_calls.append(list(codes))
            return {c: _frame(c) for c in codes if c in served_by_primary}

    reg = RateLimiterRegistry()
    reg.register("tickflow", lambda: _Counter())  # tickflow gated; tdx not registered
    provider = MarketDataProvider(
        source="tickflow", fetch=fake_fetch, chunk_size=5, max_workers=4, rate_limiters=reg
    )
    data, skipped = provider.fetch(["000001", "000002", "000003"], min_bars=1)

    assert "000002" in data  # recovered by tdx fallback
    assert skipped == []
    assert tdx_calls and tdx_calls[0] == ["000002"]  # only the unserved code fell back
    # The tickflow limiter saw the single primary request; the tdx fallback wasn't gated.
    assert ticks["count"] == len(tickflow_calls)
