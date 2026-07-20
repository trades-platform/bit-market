"""Built-in job: warm the persistent K-line disk cache for tracked A-shares.

For every tracked A-share (``cn_stock``) instrument this job keeps the four
analysis timeframes — 2h (120m), daily, weekly and monthly — warm in the
persistent K-line disk cache, fetching only what each key needs:

* **Absent key** (no history on disk) → a full ``seed_bars`` (default 300) pull,
  stored as the key's value.
* **Present key** (any history, fresh or stale) → only a short ``refresh_bars``
  (default 15) tail, merged onto the stored series (incoming bars win on
  overlap). An already-tracked code therefore costs a handful of bars per run,
  not a 300-bar re-pull.

After a run the cache is warm, so later screening / chart-wall reads over the
A-share universe are served without a backend round-trip.

Design choices worth knowing:

* **Universe** is the distinct set of ``cn_stock`` codes in the ``instruments``
  table (across all users), not the full exchange listing — bounded and cheap to
  refresh on a thin uplink.
* **Cache-key parity**: keys are built to match the screening provider's
  (``source="tickflow"``, no market hint, forward-adjusted), so both paths share
  entries rather than caching the same bars twice under different keys.
* **Incremental tail merge** keeps bandwidth low. The merge deliberately does
  not refresh the entry's TTL, so the disk cache's own TTL still forces a
  periodic full re-pull that reconciles forward-adjust drift.
* **Batched warming**: the universe is split into ``batch_size`` chunks warmed
  one at a time per frequency. The provider already fans each call into small
  concurrent sub-batches; this coarser layer bounds peak memory and confines a
  failure to a single batch instead of the whole frequency.
* **Gentler fan-out than interactive screening**: the provider's default
  ``chunk_size``/``max_workers`` (5/8) are tuned for low latency on a single
  ad-hoc screen, but during a whole-universe sweep that burst rate runs *over*
  tickflow's 120-requests/minute limit, so the backend sheds load and returns
  empty frames for some codes. This job overrides them with far fewer, larger
  concurrent requests (see ``_DEFAULT_CHUNK_SIZE``/``_DEFAULT_MAX_WORKERS``) so
  the steady-state request rate stays a small fraction of the limit — a slow but
  throttle-free background trickle. Both are job params, overridable per
  ``scheduled_jobs`` row.
* **Straggler retry**: a code the backend still drops from an otherwise-ok
  response is re-fetched (just the misses) up to ``max_retries`` times with a
  short backoff, so coverage converges within a single run rather than leaking
  the miss to the next day.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from core_data import Adjust, Frequency
from sqlalchemy import select

from app.models.instrument import Instrument, InstrumentType
# The warm job populates a dedicated scheduler K-line cache, fully isolated from
# the interactive screening cache (see get_scheduler_kline_cache); bound to the
# local name the job body uses.
from app.services.kline.cache import (
    CacheKey,
    KlineDiskCache,
    get_scheduler_kline_cache as get_kline_cache,
)
from app.services.scheduler.context import JobContext
from app.services.scheduler.registry import ParamField, job_registry
from app.services.screening.provider import MarketDataProvider

#: Timeframes warmed per instrument: 2h (120m), daily, weekly, monthly.
_FREQUENCIES: tuple[str, ...] = (
    Frequency.HOUR_2.value,
    Frequency.DAILY.value,
    Frequency.WEEKLY.value,
    Frequency.MONTHLY.value,
)
#: Bars fetched to *seed* a key with no history on disk. Generous so slower MAs
#: warm up while the backend still caps to the real available history.
_DEFAULT_SEED_BARS = 300
#: Bars fetched to *refresh* a key that already has history: a short tail that is
#: merged onto the stored series (incoming bars win on overlap), so an existing
#: code costs a handful of bars instead of a full 300-bar re-pull.
_DEFAULT_REFRESH_BARS = 15
#: Codes warmed per provider call. The provider already splits a batch into
#: small concurrent sub-batches internally; this coarser layer simply bounds how
#: many frames are held in memory at once and isolates failures to one batch.
_DEFAULT_BATCH_SIZE = 100
#: Codes per concurrent backend sub-batch for *this* job, far larger than the
#: provider's interactive default (5). tickflow processes a request's codes
#: server-side serially (~0.31s/code), so total server time is fixed; a bigger
#: chunk just means fewer, longer requests. Combined with the low worker count
#: below, the steady-state request rate (~``max_workers / (chunk * 0.31s)``)
#: stays far under tickflow's 120-requests/minute limit (~8/minute), trading
#: speed for a sweep the backend never throttles into dropping codes.
_DEFAULT_CHUNK_SIZE = 50
#: Concurrent sub-batch requests in flight for this job, well below the
#: provider's interactive default (8). Kept deliberately low so the daily sweep
#: is a gentle background trickle that never contends with interactive screening
#: or trips the backend rate limit.
_DEFAULT_MAX_WORKERS = 2
#: Extra attempts for codes a fetch returns no data for. Backend load-shedding
#: occasionally drops a code from an otherwise-ok response; re-fetching just the
#: stragglers converges coverage within a single run instead of leaking the miss
#: to the next day.
_DEFAULT_MAX_RETRIES = 2
#: Pause between retry attempts, giving a transient/throttled backend a moment to
#: recover before the straggler codes are re-fetched. Runs in a worker thread, so
#: a blocking sleep here never stalls the scheduler's event loop.
_RETRY_BACKOFF_SECONDS = 2.0
#: A-share cache-key fields. These mirror the screening provider's key for a
#: market-less, forward-adjusted code (``source="tickflow"``) so the entries
#: warmed here are byte-for-byte the ones that pipeline later reads.
_SOURCE = "tickflow"
_ADJUST = str(Adjust.FORWARD)


def _key(code: str, freq: str) -> CacheKey:
    """Build the disk-cache key for an A-share *code* at *freq*."""
    return CacheKey(source=_SOURCE, market=None, code=code, freq=freq, adjust=_ADJUST)


def _chunk(codes: list[str], size: int) -> list[list[str]]:
    """Split *codes* into consecutive chunks of at most *size* (>=1)."""
    size = max(1, size)
    return [codes[i : i + size] for i in range(0, len(codes), size)]


def _fetch_and_merge(
    cache: KlineDiskCache,
    provider: MarketDataProvider,
    keys: dict[str, CacheKey],
    freq: str,
    codes: list[str],
    bars: int,
    max_retries: int,
) -> int:
    """Fetch *codes* at *freq*/*bars* and merge each frame into *cache*.

    Codes the backend returns no data for (load-shedding / transient errors) are
    re-fetched up to *max_retries* times, the pending set shrinking each pass, so
    a sweep converges within one run instead of leaking misses to the next day. A
    code that is genuinely dataless simply exhausts its retries and is left out.

    Returns how many codes resolved with data and were merged. Blocking (backend
    fetch + SQLite writes + retry backoff), so the caller runs it off the event loop.
    """
    if not codes:
        return 0
    merged = 0
    pending = list(codes)
    for attempt in range(max_retries + 1):
        data, skipped = provider.fetch(pending, bars, freq)
        for code, df in data.items():
            if cache.merge(keys[code], df) is not None:
                merged += 1
        if not skipped or attempt >= max_retries:
            break
        # Re-fetch only the stragglers, after a short pause for a throttled
        # backend to recover.
        pending = skipped
        time.sleep(_RETRY_BACKOFF_SECONDS)
    return merged


def _warm_batch(
    cache: KlineDiskCache,
    provider: MarketDataProvider,
    keys: dict[str, CacheKey],
    freq: str,
    seed_bars: int,
    refresh_bars: int,
    max_retries: int,
) -> tuple[int, int]:
    """Warm one batch for *freq*; return ``(seeded, refreshed)`` counts.

    Keys already present on disk (any freshness) take the cheap path: a short
    ``refresh_bars`` tail merged onto their history. Keys with no history are
    seeded with the full ``seed_bars``. The presence check is one batched store
    read, and the two fetch groups each reuse the provider's concurrent batching
    and retry stragglers up to *max_retries* times.
    """
    existing = cache.stored_keys(list(keys.values()))
    seed = [code for code, key in keys.items() if key not in existing]
    refresh = [code for code, key in keys.items() if key in existing]
    seeded = _fetch_and_merge(cache, provider, keys, freq, seed, seed_bars, max_retries)
    refreshed = _fetch_and_merge(
        cache, provider, keys, freq, refresh, refresh_bars, max_retries
    )
    return seeded, refreshed


async def _cn_stock_codes(ctx: JobContext) -> list[str]:
    """Distinct ``cn_stock`` codes across all users, sorted for stable batching.

    Codes whose name contains "ST" (including \*ST, ST, S\*ST variants) are
    excluded — these stocks have limited trading and rarely useful kline data.
    """
    rows = (
        await ctx.db.execute(
            select(Instrument.code, Instrument.name)
            .where(Instrument.type == InstrumentType.CN_STOCK.value)
            .distinct()
        )
    ).all()
    return sorted({str(code) for code, name in rows if "ST" not in (name or "").upper()})


@job_registry.job(
    name="cache_a_share_klines",
    description="Warm the disk cache with tracked A-share klines at 2h/1d/1w/1M.",
    requires_code=False,
    params=(
        ParamField(
            name="seed_bars",
            label="首次抓取K线数",
            type="int",
            default=_DEFAULT_SEED_BARS,
            help="磁盘上无历史的键，首次全量拉取的根数。",
        ),
        ParamField(
            name="refresh_bars",
            label="增量刷新K线数",
            type="int",
            default=_DEFAULT_REFRESH_BARS,
            help="已有历史的键，每次只补的尾部根数（合并入库）。",
        ),
        ParamField(
            name="batch_size",
            label="每批代码数",
            type="int",
            default=_DEFAULT_BATCH_SIZE,
            help="一次写入内存的代码数，越大占用内存越多。",
        ),
        ParamField(
            name="chunk_size",
            label="每请求代码数",
            type="int",
            default=_DEFAULT_CHUNK_SIZE,
            help="单个后端请求携带的代码数。",
        ),
        ParamField(
            name="max_workers",
            label="并发请求数",
            type="int",
            default=_DEFAULT_MAX_WORKERS,
            help="同时在途的后端请求数，越低对后端越温和。",
        ),
        ParamField(
            name="max_retries",
            label="失败重试次数",
            type="int",
            default=_DEFAULT_MAX_RETRIES,
            help="被后端丢弃的代码额外重试的次数。",
        ),
    ),
)
async def cache_a_share_klines(
    ctx: JobContext,
    _state: dict[str, Any] | None,
    *,
    seed_bars: int = _DEFAULT_SEED_BARS,
    refresh_bars: int = _DEFAULT_REFRESH_BARS,
    batch_size: int = _DEFAULT_BATCH_SIZE,
    chunk_size: int = _DEFAULT_CHUNK_SIZE,
    max_workers: int = _DEFAULT_MAX_WORKERS,
    max_retries: int = _DEFAULT_MAX_RETRIES,
    **_: Any,
) -> dict[str, Any]:
    cache = get_kline_cache()
    if cache is None:
        # No persistent cache configured: a warm run would fetch then discard, so
        # do nothing and report it rather than hammer the backend for no benefit.
        return {"state": {"cache": "disabled"}, "payload": None}

    codes = await _cn_stock_codes(ctx)
    if not codes:
        return {
            "state": {"codes": 0, "seeded": 0, "refreshed": 0, "warmed": 0, "by_frequency": {}},
            "payload": None,
        }

    # Cache-less provider: it only does the raw backend fetch; this job owns the
    # presence check and the merge so an existing key costs a short tail, not 300
    # bars. Larger chunks / fewer workers than the interactive default keep the
    # whole-universe sweep under tickflow's per-minute request limit.
    provider = MarketDataProvider(chunk_size=chunk_size, max_workers=max_workers)
    batches = _chunk(codes, batch_size)
    by_frequency: dict[str, int] = {}
    seeded_total = 0
    refreshed_total = 0
    for freq in _FREQUENCIES:
        freq_seeded = 0
        freq_refreshed = 0
        for batch in batches:
            keys = {code: _key(code, freq) for code in batch}
            # All of presence-check + fetch + merge is blocking; warm one batch at
            # a time off the event loop so peak memory stays bounded and a failing
            # batch never sinks the whole frequency.
            seeded, refreshed = await asyncio.to_thread(
                _warm_batch, cache, provider, keys, freq, seed_bars, refresh_bars, max_retries
            )
            freq_seeded += seeded
            freq_refreshed += refreshed
        by_frequency[freq] = freq_seeded + freq_refreshed
        seeded_total += freq_seeded
        refreshed_total += freq_refreshed

    return {
        "state": {
            "codes": len(codes),
            "batches": len(batches),
            "seeded": seeded_total,
            "refreshed": refreshed_total,
            "warmed": seeded_total + refreshed_total,
            "by_frequency": by_frequency,
        },
        "payload": None,
    }
