"""Tests for the K-line disk cache (whole-value, TTL, single-flight)."""

from __future__ import annotations

import threading
import time

import pandas as pd
import pytest

from app.services.kline.cache import (
    CacheKey,
    KlineDiskCache,
    SQLiteStore,
    StoredEntry,
    _BATCH_READ_KEYS,
)
from app.services.screening.provider import MarketDataProvider


def make_df(
    n: int = 5,
    start: str = "2024-01-01",
    freq: str = "1min",
    base: float = 100.0,
    attrs: dict | None = None,
) -> pd.DataFrame:
    """Build a minimal valid OHLCV frame with a DatetimeIndex."""
    idx = pd.date_range(start, periods=n, freq=freq)
    df = pd.DataFrame(
        {
            "open": [base + i for i in range(n)],
            "high": [base + i + 1 for i in range(n)],
            "low": [base + i - 1 for i in range(n)],
            "close": [base + i + 0.5 for i in range(n)],
            "volume": [1000 + i for i in range(n)],
        },
        index=idx,
    )
    if attrs:
        df.attrs.update(attrs)
    return df


class FakeClock:
    """A manually-advanced monotonic-ish clock for TTL tests."""

    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _key(code: str = "AAA", freq: str = "1m", market: str | None = None) -> CacheKey:
    source = "nanhua" if market and market.startswith("cn_future") else "default"
    return CacheKey(source=source, market=market, code=code, freq=freq, adjust="default")


@pytest.fixture
def cache(tmp_path):
    store = SQLiteStore(tmp_path / "kline-cache.db")
    c = KlineDiskCache(store, ttl_seconds=100.0)
    yield c
    c.close()


@pytest.fixture
def clocked_cache(tmp_path):
    clock = FakeClock(1000.0)
    store = SQLiteStore(tmp_path / "clocked-cache.db")
    c = KlineDiskCache(store, ttl_seconds=100.0, clock=clock)
    yield c, clock
    c.close()


def _never():  # pragma: no cover - used as a fetch that must not run
    pytest.fail("backend fetch should not have been called")


# --------------------------------------------------------------------------- #
# 5.1 Key identity
# --------------------------------------------------------------------------- #


def test_distinct_entries_per_freq(cache):
    k1 = _key(freq="1m")
    k5 = _key(freq="5m")
    cache.get(k1, lambda: make_df(base=100))
    cache.get(k5, lambda: make_df(base=200))

    assert cache.get(k1, _never)["close"].iloc[0] == 100.5
    assert cache.get(k5, _never)["close"].iloc[0] == 200.5


def test_code_case_preserved_never_folded(cache):
    lower = _key(code="m2609", market="cn_future_index")
    upper = _key(code="M8888", market="cn_future_index")
    cache.get(lower, lambda: make_df(base=10))
    cache.get(upper, lambda: make_df(base=20))

    assert cache.get(lower, _never)["close"].iloc[0] == 10.5
    assert cache.get(upper, _never)["close"].iloc[0] == 20.5
    # A case-folded key is a different identity and must miss.
    folded = _key(code="M2609", market="cn_future_index")
    assert cache._store.get(folded) is None


# --------------------------------------------------------------------------- #
# 5.2 Whole-value round-trip + overwrite
# --------------------------------------------------------------------------- #


def test_roundtrip_preserves_attrs(cache):
    df = make_df(attrs={"name": "硅铁", "adjust": "qfq"})
    k = _key()
    cache.get(k, lambda: df)
    out = cache.get(k, _never)
    assert out.attrs["name"] == "硅铁"
    assert out.attrs["adjust"] == "qfq"
    pd.testing.assert_frame_equal(out, df)


def test_overwrite_replaces_not_merges(clocked_cache):
    cache, clock = clocked_cache
    k = _key()
    cache.get(k, lambda: make_df(n=5, base=100))
    clock.t += 200  # expire the entry
    out = cache.get(k, lambda: make_df(n=3, base=500))
    assert len(out) == 3
    assert out["close"].iloc[0] == 500.5
    # Fresh again; the old 5-bar value is gone, not merged.
    out2 = cache.get(k, _never)
    assert len(out2) == 3


# --------------------------------------------------------------------------- #
# 5.3 TTL
# --------------------------------------------------------------------------- #


def test_fresh_hit_serves_without_backend(clocked_cache):
    cache, clock = clocked_cache
    k = _key()
    calls = []
    cache.get(k, lambda: (calls.append(1), make_df())[1])
    clock.t += 50  # still within TTL
    cache.get(k, _never)
    assert len(calls) == 1


def test_expired_entry_triggers_refetch(clocked_cache):
    cache, clock = clocked_cache
    k = _key()
    cache.get(k, lambda: make_df(base=1))
    clock.t += 150  # past TTL
    calls = []
    out = cache.get(k, lambda: (calls.append(1), make_df(base=300))[1])
    assert len(calls) == 1
    assert out["close"].iloc[0] == 300.5


# --------------------------------------------------------------------------- #
# 5.4 No window matching
# --------------------------------------------------------------------------- #


def test_smaller_window_slices_from_cache(cache):
    k = _key()
    cache.get(k, lambda: make_df(n=10))
    out = cache.get(k, _never, bars=3)
    assert len(out) == 3


def test_larger_window_returns_cached_as_is(cache):
    k = _key()
    cache.get(k, lambda: make_df(n=5))
    out = cache.get(k, _never, bars=50)
    assert len(out) == 5


def test_start_slice_retains_attrs(cache):
    k = _key()
    cache.get(k, lambda: make_df(n=10, attrs={"name": "x"}))
    out = cache.get(k, _never, start="2024-01-01 00:03:00")
    assert len(out) == 7
    assert out.attrs["name"] == "x"


# --------------------------------------------------------------------------- #
# 5.5 Single-flight
# --------------------------------------------------------------------------- #


def test_concurrent_misses_one_fetch(cache):
    k = _key()
    calls = []
    release = threading.Event()

    def slow_fetch():
        calls.append(1)
        release.wait(2)
        return make_df()

    threads = [threading.Thread(target=lambda: cache.get(k, slow_fetch)) for _ in range(5)]
    for t in threads:
        t.start()
    time.sleep(0.1)  # let waiters register against the owner's in-flight event
    release.set()
    for t in threads:
        t.join(5)

    assert len(calls) == 1
    assert cache.get(k, _never) is not None


def test_two_keys_fetch_concurrently(cache):
    barrier = threading.Barrier(2, timeout=3)
    k1, k2 = _key(code="A"), _key(code="B")

    def fetch():
        barrier.wait()  # both must arrive simultaneously, proving concurrency
        return make_df()

    t1 = threading.Thread(target=lambda: cache.get(k1, fetch))
    t2 = threading.Thread(target=lambda: cache.get(k2, fetch))
    t1.start()
    t2.start()
    t1.join(5)
    t2.join(5)

    assert cache.get(k1, _never) is not None
    assert cache.get(k2, _never) is not None


# --------------------------------------------------------------------------- #
# 5.6 Clean-on-store
# --------------------------------------------------------------------------- #


def test_clean_collapses_duplicates_and_drops_nan(cache):
    idx = pd.to_datetime(
        [
            "2024-01-01 00:00",
            "2024-01-01 00:00",  # duplicate timestamp
            "2024-01-01 00:01",
            "2024-01-01 00:02",
        ]
    )
    df = pd.DataFrame(
        {
            "open": [1.0, 2.0, 3.0, 4.0],
            "high": [1.0, 2.0, 3.0, 4.0],
            "low": [1.0, 2.0, 3.0, 4.0],
            "close": [1.0, 2.0, 3.0, float("nan")],  # last bar unusable
            "volume": [10, 20, 30, 40],
        },
        index=idx,
    )
    k = _key()
    out = cache.get(k, lambda: df)
    assert out.index.is_unique
    # duplicate 00:00 collapsed (keep last), NaN-close 00:02 dropped -> 2 bars.
    assert len(out) == 2
    assert out.loc["2024-01-01 00:00", "close"] == 2.0


# --------------------------------------------------------------------------- #
# 5.7 Deserialize failure self-heals
# --------------------------------------------------------------------------- #


def test_corrupt_entry_refetches(cache):
    k = _key()
    cache.get(k, lambda: make_df(base=1))
    cache._store.put(
        k, StoredEntry(payload=b"not a pickle", fetched_at=cache._clock(), bars=1)
    )
    calls = []
    out = cache.get(k, lambda: (calls.append(1), make_df(base=9))[1])
    assert len(calls) == 1
    assert out["close"].iloc[0] == 9.5


# --------------------------------------------------------------------------- #
# 5.8 Purge + persistence
# --------------------------------------------------------------------------- #


def test_purge_removes_only_expired(clocked_cache):
    cache, clock = clocked_cache
    old = _key(code="OLD")
    new = _key(code="NEW")
    cache.get(old, lambda: make_df())  # fetched_at = 1000
    clock.t += 200
    cache.get(new, lambda: make_df())  # fetched_at = 1200

    # cutoff = clock(1200) - ttl(100) = 1100; only OLD (1000) is expired.
    removed = cache.purge()
    assert removed == 1
    assert cache._store.get(old) is None
    assert cache._store.get(new) is not None


def test_sqlite_persists_across_connections(tmp_path):
    path = tmp_path / "persist.db"
    k = _key()

    cache = KlineDiskCache(SQLiteStore(path), ttl_seconds=10_000)
    cache.get(k, lambda: make_df(base=42))
    cache.close()

    reopened = KlineDiskCache(SQLiteStore(path), ttl_seconds=10_000)
    out = reopened.get(k, _never)
    assert out["close"].iloc[0] == 42.5
    reopened.close()


# --------------------------------------------------------------------------- #
# 5.9 Batch retrieval + screening
# --------------------------------------------------------------------------- #


def test_get_many_reports_hits_and_misses(cache):
    k1, k2 = _key(code="A"), _key(code="B")
    cache.get(k1, lambda: make_df(base=1))  # pre-warm k1

    fetched: list[CacheKey] = []

    def fetch_missing(missing):
        fetched.extend(missing)
        return {k2: make_df(base=2)}

    out = cache.get_many([k1, k2], fetch_missing)
    assert set(out) == {k1, k2}
    assert fetched == [k2]  # only the miss is fetched

    # Second call: all fresh, no backend.
    out2 = cache.get_many([k1, k2], lambda m: pytest.fail("all should be fresh"))
    assert set(out2) == {k1, k2}


def test_get_many_batched_read_large(cache):
    # Exercise the chunked row-value IN read across more than one batch.
    keys = [_key(code=f"C{i:04d}") for i in range(_BATCH_READ_KEYS + 25)]
    frames = {k: make_df(n=3, base=i) for i, k in enumerate(keys)}
    cache.get_many(keys, lambda missing, f=frames: {k: f[k] for k in missing})

    out = cache.get_many(keys, lambda m: pytest.fail("all should be fresh"))
    assert set(out) == set(keys)
    # A market=None key round-trips to the exact same identity through the store.
    assert keys[0].market is None
    assert out[keys[0]] is not None


def test_get_many_coalesces_concurrent_overlapping_misses(cache):
    # Two batches share key B; B must be fetched exactly once across both.
    kA, kB, kC = _key(code="A"), _key(code="B"), _key(code="C")
    release = threading.Event()
    fetched: list[CacheKey] = []
    lock = threading.Lock()

    def fetch_missing(missing):
        with lock:
            fetched.extend(missing)
        release.wait(2)  # hold both batches in their fetch window
        return {k: make_df(base=1) for k in missing}

    results: dict[str, set] = {}

    def run(name, keys):
        results[name] = set(cache.get_many(keys, fetch_missing))

    t1 = threading.Thread(target=run, args=("t1", [kA, kB]))
    t2 = threading.Thread(target=run, args=("t2", [kB, kC]))
    t1.start()
    t2.start()
    time.sleep(0.1)  # let both claim before either returns
    release.set()
    t1.join(5)
    t2.join(5)

    assert results["t1"] == {kA, kB}
    assert results["t2"] == {kB, kC}
    # B claimed by exactly one batch; the other awaited it -> no duplicate fetch.
    assert set(fetched) == {kA, kB, kC}
    assert len(fetched) == 3
    assert fetched.count(kB) == 1


# --------------------------------------------------------------------------- #
# Incremental merge
# --------------------------------------------------------------------------- #


def test_merge_into_empty_stores_segment(cache):
    k = _key()
    seg = make_df(n=4, base=10)
    out = cache.merge(k, seg)
    assert len(out) == 4
    # Now retrievable as a fresh hit.
    assert len(cache.get(k, _never)) == 4


def test_merge_extends_history(cache):
    k = _key()
    cache.get(k, lambda: make_df(n=5, start="2024-01-01 00:00", base=100))
    # A later, non-overlapping segment.
    seg = make_df(n=3, start="2024-01-01 00:05", base=200)
    out = cache.merge(k, seg)
    assert len(out) == 8
    assert out.index.is_monotonic_increasing
    assert out.index.is_unique


def test_merge_incoming_wins_on_overlap(cache):
    k = _key()
    # Cached bars 00:00..00:04 at base 100.
    cache.get(k, lambda: make_df(n=5, start="2024-01-01 00:00", base=100))
    # Segment overlaps 00:03,00:04 (re-priced) and adds 00:05,00:06.
    seg = make_df(n=4, start="2024-01-01 00:03", base=500)
    out = cache.merge(k, seg)

    assert len(out) == 7  # 00:00..00:06, overlaps collapsed
    assert out.index.is_unique
    # Overlapping timestamps carry the incoming segment's values.
    assert out.loc["2024-01-01 00:03", "close"] == 500.5
    assert out.loc["2024-01-01 00:04", "close"] == 501.5
    # Non-overlapping historical bar is untouched.
    assert out.loc["2024-01-01 00:00", "close"] == 100.5


def test_merge_does_not_reset_ttl(clocked_cache):
    cache, clock = clocked_cache
    k = _key()
    cache.get(k, lambda: make_df(n=3, attrs={"name": "old"}))  # fetched_at = 1000
    clock.t += 50  # t=1050, still within the TTL of 100
    out = cache.merge(k, make_df(n=2, start="2024-01-01 00:03", attrs={"name": "new"}))
    assert out.attrs["name"] == "new"
    assert len(out) == 5
    # Fresh against the original anchor, so served as a hit right after the merge.
    assert len(cache.get(k, _never)) == 5
    # ...but merge did not push the anchor forward: once the original fetch's TTL
    # elapses the entry expires and is refetched wholesale.
    clock.t += 60  # t=1110 > 1000 + 100
    refetched = []
    cache.get(k, lambda: (refetched.append(1), make_df(n=1, base=7))[1])
    assert refetched == [1]


def test_merge_empty_segment_is_noop(cache):
    k = _key()
    cache.get(k, lambda: make_df(n=5))
    same = cache.merge(k, make_df(n=0))
    assert len(same) == 5
    assert cache.merge(_key(code="MISSING"), make_df(n=0)) is None


def test_screening_provider_serves_cached_without_backend(cache):
    calls = {"n": 0}

    def fake_fetch(codes, *, freq, start, adjust, source, market):
        calls["n"] += 1
        return {c: make_df(base=10) for c in codes}

    provider = MarketDataProvider(fetch=fake_fetch, cache=cache)
    data, skipped = provider.fetch(["AAA", "BBB"], min_bars=5)
    assert set(data) == {"AAA", "BBB"}
    assert skipped == []
    first = calls["n"]

    # Re-fetch the same codes/freq: served from cache, backend untouched.
    data2, _ = provider.fetch(["AAA", "BBB"], min_bars=5)
    assert set(data2) == {"AAA", "BBB"}
    assert calls["n"] == first
