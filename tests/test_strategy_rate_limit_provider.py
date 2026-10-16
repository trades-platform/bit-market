"""Shared cross-process tickflow budget, provider extension and forward-adjust guard (4.1, 4.1a, 4.7)."""

from __future__ import annotations

import multiprocessing as mp
import threading
import time

import pandas as pd
import pytest
from core_data import Adjust, Frequency

from app.core.rate_limit import (
    RateLimiterRegistry,
    RateLimitUnavailable,
    SharedSlidingWindowRateLimiter,
    get_tickflow_rate_limiter,
)
from app.services.screening.provider import MarketDataProvider
from app.services.strategy.runtime import ProviderMarketData, evaluate
from tests.strategy_helpers import CODES, TODAY, at, daily_frames, fixed_clock, minute_frame


def _max_in_window(times: list[float], window: float) -> int:
    ordered = sorted(times)
    return max((sum(1 for s in ordered if t - window < s <= t) for t in ordered), default=0)


def _recording_clock():
    """A wall clock that remembers, per thread, the value of its last call: after acquire()
    returns, that is exactly the timestamp the limiter recorded for this admission."""
    local = threading.local()

    def clock():
        local.last = time.time()
        return local.last

    return clock, local


def _worker(path: str, max_calls: int, window: float, threads: int, per_thread: int, queue) -> None:
    clock, local = _recording_clock()
    limiter = SharedSlidingWindowRateLimiter(path, max_calls, window, _clock=clock)
    stamps: list[float] = []
    lock = threading.Lock()

    def run():
        for _ in range(per_thread):
            limiter.acquire()
            with lock:
                stamps.append(local.last)

    pool = [threading.Thread(target=run) for _ in range(threads)]
    for t in pool:
        t.start()
    for t in pool:
        t.join()
    queue.put(stamps)


def test_two_processes_and_threads_share_one_window(tmp_path):
    path = str(tmp_path / "rl.db")
    ctx = mp.get_context("fork")
    queue = ctx.Queue()
    procs = [ctx.Process(target=_worker, args=(path, 5, 0.6, 3, 3, queue)) for _ in range(2)]
    for p in procs:
        p.start()
    stamps = [s for _ in procs for s in queue.get(timeout=60)]
    for p in procs:
        p.join(timeout=60)
    assert len(stamps) == 18
    assert _max_in_window(stamps, 0.6) <= 5


def test_unreachable_store_raises_and_never_admits(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    limiter = SharedSlidingWindowRateLimiter(blocker / "sub" / "rl.db", 5, 1.0)   # parent is a file
    with pytest.raises(RateLimitUnavailable):
        limiter.acquire()


def test_concurrent_first_use_of_a_fresh_store_never_reports_it_unavailable(tmp_path):
    for trial in range(10):
        path = tmp_path / f"rl-{trial}.db"
        limiters = [SharedSlidingWindowRateLimiter(path, 100, 1.0) for _ in range(6)]
        barrier = threading.Barrier(len(limiters))
        errors = []

        def first_use(limiter, barrier=barrier, errors=errors):
            barrier.wait()
            try:
                limiter.acquire()
            except RateLimitUnavailable as exc:
                errors.append(exc)

        threads = [threading.Thread(target=first_use, args=(lim,)) for lim in limiters]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == [], f"trial {trial}: {errors}"


def test_mixed_processes_keep_the_shared_bound(tmp_path):
    good = str(tmp_path / "rl.db")
    clock, local = _recording_clock()
    healthy = [SharedSlidingWindowRateLimiter(good, 4, 0.5, _clock=clock) for _ in range(2)]
    broken = SharedSlidingWindowRateLimiter(tmp_path / "missing-dir-file" / "x.db", 4, 0.5)
    (tmp_path / "missing-dir-file").write_text("not a directory")
    stamps = []
    failures = 0

    def use(limiter, n):
        nonlocal failures
        for _ in range(n):
            try:
                limiter.acquire()
                stamps.append(local.last)
            except RateLimitUnavailable:
                failures += 1

    threads = [threading.Thread(target=use, args=(lim, 4)) for lim in (*healthy, broken)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert failures == 4
    assert len(stamps) == 8 and _max_in_window(stamps, 0.5) <= 4


def test_tickflow_limiter_is_the_shared_one():
    limiter = get_tickflow_rate_limiter()
    assert isinstance(limiter, SharedSlidingWindowRateLimiter)
    assert limiter.max_calls >= 1 and limiter.window == 60.0


# --------------------------------------------------------------------------- provider


class _Recorder:
    def __init__(self):
        self.calls = 0

    def acquire(self):
        self.calls += 1


class _Failing:
    def acquire(self):
        raise RateLimitUnavailable("store down")


def _registry(limiter) -> RateLimiterRegistry:
    reg = RateLimiterRegistry()
    reg.register("tickflow", lambda: limiter)
    return reg


def test_fetch_since_passes_start_frequency_and_markets_through_the_limiter():
    seen = []

    def fetch(codes, *, freq, start, adjust, source, market=None):
        seen.append((list(codes), freq, start, adjust, source, market))
        return {c: minute_frame(TODAY, 10.0, "10:00") for c in codes}

    rec = _Recorder()
    provider = MarketDataProvider(fetch=fetch, rate_limiters=_registry(rec), strict_rate_limit=True)
    start = at(0, 0)
    data, skipped = provider.fetch_since(["510300", "518880"], start, Frequency.MINUTE_1.value,
                                         markets={"518880": "cn_etf"})
    assert skipped == [] and set(data) == {"510300", "518880"}
    assert {s[1] for s in seen} == {"1m"} and {s[2] for s in seen} == {start}
    assert {s[3] for s in seen} == {Adjust.FORWARD}
    assert ("cn_etf" in {s[5] for s in seen})
    assert rec.calls == len(seen)


def test_strict_provider_raises_lenient_provider_skips():
    def fetch(codes, *, source=None, **kw):
        return {c: daily_frames()[c] for c in codes} if source == "tickflow" else {}

    strict = MarketDataProvider(fetch=fetch, rate_limiters=_registry(_Failing()), strict_rate_limit=True)
    with pytest.raises(RateLimitUnavailable):
        strict.fetch(["510300"], 60, "1d")
    lenient = MarketDataProvider(fetch=fetch, rate_limiters=_registry(_Failing()))
    data, skipped = lenient.fetch(["510300"], 60, "1d")
    assert data == {} and skipped == ["510300"]


def test_straggler_retry_and_minute_rereads_each_consume_an_admission():
    frames = daily_frames()
    daily_calls = {"n": 0}
    minute_calls = {"n": 0}

    def fetch(codes, *, freq, start, adjust, source, market=None):
        if source != "tickflow":
            return {}                      # the provider's tdx fallback has nothing either
        if freq == "1d":
            daily_calls["n"] += 1
            return {c: frames[c] for c in codes if not (daily_calls["n"] == 1 and c == "159915")}
        minute_calls["n"] += 1
        until = "14:48" if minute_calls["n"] < 3 else "14:50"
        return {c: minute_frame(TODAY, float(frames[c].close.iloc[-2]), until if c == "510500" else "14:50")
                for c in codes}

    rec = _Recorder()
    provider = MarketDataProvider(source="tickflow", fetch=fetch, rate_limiters=_registry(rec), strict_rate_limit=True)
    from tests.test_strategy_runtime import cutoff_spec, members

    at_cutoff = at(14, 50, 20)
    ev = evaluate(cutoff_spec(), members(), ProviderMarketData(provider), trigger="schedule",
                  clock=fixed_clock(at_cutoff), sleep=lambda s: None)
    assert ev.status == "ok"
    # tdx fallback retries go to an unregistered source (no limiter); tickflow requests all admitted.
    tickflow_requests = 1 + 2 + 1 + 1    # minutes, two re-reads, daily, daily straggler
    assert rec.calls == tickflow_requests
    assert ev.today.rereads == 2 and ev.today.stale == {}     # caught up on the second re-read


def test_default_provider_is_forward_adjusted():
    assert MarketDataProvider()._adjust == Adjust.FORWARD
    assert ProviderMarketData()._provider._strict_rate_limit is True
    assert ProviderMarketData()._provider._adjust == Adjust.FORWARD


def test_codes_are_plain_frames():
    assert isinstance(daily_frames()[CODES[0]].index, pd.DatetimeIndex)
