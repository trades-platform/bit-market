"""Rate limiter + per-source registry tests (no real backend)."""

from __future__ import annotations

import threading
import time

import pytest

from app.core.rate_limit import (
    RATE_WINDOW_SECONDS,
    RateLimiterRegistry,
    SlidingWindowRateLimiter,
    get_rate_limiter,
    get_tickflow_rate_limiter,
)


class _FakeTime:
    """Deterministic monotonic clock + sleep: sleep advances the clock."""

    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.t

    def sleep(self, secs: float) -> None:
        self.sleeps.append(secs)
        self.t += secs


def _max_in_any_window(times: list[float], window: float) -> int:
    """Max count of admissions within any trailing ``window``."""
    ordered = sorted(times)
    best = 0
    for t in ordered:
        lo = t - window
        best = max(best, sum(1 for s in ordered if lo < s <= t))
    return best


# --- SlidingWindowRateLimiter -------------------------------------------------


def test_rejects_invalid_cap() -> None:
    with pytest.raises(ValueError):
        SlidingWindowRateLimiter(max_calls=0)


def test_admits_under_cap_then_waits_full_windows() -> None:
    """12 admissions at cap=5/window=60: 5 at t=0, 5 at t=60, 2 at t=120."""
    ft = _FakeTime()
    lim = SlidingWindowRateLimiter(max_calls=5, window=60.0, _clock=ft.clock, _sleep=ft.sleep)
    times: list[float] = []
    for _ in range(12):
        lim.acquire()
        times.append(ft.clock())

    assert _max_in_any_window(times, 60.0) == 5
    assert ft.t == 120.0  # two full-window waits
    assert len(ft.sleeps) == 2  # only the two window-full calls blocked


def test_concurrent_callers_share_one_budget() -> None:
    """6 threads x 5 acquires through one limiter: blocking is real, count exact."""
    cap, window = 10, 0.4
    lim = SlidingWindowRateLimiter(max_calls=cap, window=window)
    count = 0
    lock = threading.Lock()

    def hammer() -> None:
        nonlocal count
        for _ in range(5):
            lim.acquire()
            with lock:
                count += 1

    threads = [threading.Thread(target=hammer) for _ in range(6)]  # 30 acquires
    start = time.monotonic()
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    elapsed = time.monotonic() - start

    assert count == 30
    # 30 / cap 10 = 3 waves -> the last two had to wait ~window each.
    assert elapsed >= 2 * window - 0.15


# --- RateLimiterRegistry ------------------------------------------------------


def test_registry_returns_none_for_unregistered_source() -> None:
    assert RateLimiterRegistry().get("tickflow") is None


def test_registry_builds_lazily_and_caches_singleton() -> None:
    builds = {"n": 0}

    def factory() -> SlidingWindowRateLimiter:
        builds["n"] += 1
        return SlidingWindowRateLimiter(max_calls=5)

    reg = RateLimiterRegistry()
    reg.register("tickflow", factory)
    a = reg.get("tickflow")
    b = reg.get("tickflow")
    assert a is b
    assert builds["n"] == 1  # factory called once, limiter cached


def test_registry_thread_safe_double_build() -> None:
    """Concurrent first-get of one source builds exactly one limiter."""
    builds = {"n": 0}
    lock = threading.Lock()

    def factory() -> SlidingWindowRateLimiter:
        with lock:
            builds["n"] += 1
        return SlidingWindowRateLimiter(max_calls=5)

    reg = RateLimiterRegistry()
    reg.register("tdx", factory)
    results: list[object] = []

    def grab() -> None:
        results.append(reg.get("tdx"))

    threads = [threading.Thread(target=grab) for _ in range(16)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert builds["n"] == 1
    assert all(r is results[0] for r in results)


def test_registry_instances_are_isolated() -> None:
    r1 = RateLimiterRegistry()
    r2 = RateLimiterRegistry()
    r1.register("tickflow", lambda: SlidingWindowRateLimiter(max_calls=5))
    assert r1.get("tickflow") is not None
    assert r2.get("tickflow") is None  # separate registries don't share


def test_default_registry_serves_tickflow() -> None:
    # The process-wide singleton is wired with tickflow at import.
    assert get_rate_limiter("tickflow") is get_tickflow_rate_limiter()
    assert get_tickflow_rate_limiter().window == RATE_WINDOW_SECONDS
    assert get_tickflow_rate_limiter().max_calls >= 1
    assert get_rate_limiter("tdx") is None  # not registered yet
