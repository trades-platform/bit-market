"""Built-in job: scan a ``(type, code)`` universe and persist price-to-MA proximity.

Mirrors :mod:`app.services.scheduler.jobs.trend_streak_scan` end to end — same
universe resolution, same disk-cache-bound provider, same four-timeframe batched
read — but instead of trend streaks it computes, per instrument per timeframe,
how close price sits to its MA20 / MA60: the signed deviation, the trailing
convergence-bar count, the MA value and its angle. Those objective fields are
upserted into ``ma_proximity_state``; whether they amount to "slowly approaching
MA" (proximity band, trend direction, convergence) is decided at query time, so
no threshold is baked into the run.

Reads go through the **same market-data provider the web / screening path uses**
(:class:`MarketDataProvider` bound to the disk cache): a fresh timeframe is
served from the cache without a backend round-trip, while a missing or stale one
is fetched from the backend and stored under the same key. Each instrument is
routed by type exactly as the interactive app routes it. An instrument whose
frame cannot be obtained, or is too short to warm up MA20, is skipped for that
timeframe. The job is idempotent: snapshots are recomputed from the (re)fetched
klines each run, so a missed or extra run cannot skew them.

The universe is resolved from the instruments table (distinct across users) and
narrowed by optional params: ``scope_type`` (one instrument type), ``group_id``
(members of a group), or an explicit ``codes`` list of ``{"type", "code"}``.
Futures are further restricted to their **index** contract (``XX8888``); the
continuous and dated main contracts are skipped (see
:func:`app.services.scheduler.universe.keep_pair`).
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog
from core_data import Frequency

from app.core.parallel import auto_workers, map_shards
from app.crud.ma_proximity_state import upsert_ma_proximity_state_many
from app.services.analysis.ma_proximity import MaProximity
from app.services.indicators import MIN_BARS
# Scheduler jobs share a dedicated K-line cache, fully isolated from the
# interactive screening cache (see get_scheduler_kline_cache); bound to the
# local name the job body uses.
from app.services.kline.cache import (
    cache_stats_snapshot,
    get_scheduler_kline_cache as get_kline_cache,
    log_cache_stats,
)
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs._workers import compute_proximity_shard
from app.services.scheduler.jobs.choices import SCOPE_TYPE_OPTIONS
from app.services.scheduler.registry import ParamField, job_registry
from app.services.scheduler.universe import UniverseMember, resolve_universe
from app.services.screening.provider import MarketDataProvider

#: Timeframes computed per instrument (2h, daily, weekly, monthly) — identical to
#: ``trend_streak_scan`` so the same disk-cache entries are reused.
_FREQUENCIES: tuple[str, str, str, str] = (
    Frequency.HOUR_2.value,
    Frequency.DAILY.value,
    Frequency.WEEKLY.value,
    Frequency.MONTHLY.value,
)
#: Bars read per frequency. Generous so the slower MAs warm up when history
#: allows; short-history frames simply leave the MA60 fields ``None``.
_BARS = MIN_BARS + 60

#: Codes fetched per provider call. Batching lets the provider's chunked
#: concurrency (chunk_size / max_workers) parallelise the backend round-trips.
_BATCH_SIZE = 50

logger = structlog.get_logger(__name__)


def _read_batch(
    provider: MarketDataProvider, pairs: list[UniverseMember]
) -> dict[str, list[Any]]:
    """Read every code's four frames in batched provider calls.

    One ``fetch`` per frequency for the whole *pairs* batch (rather than per
    code), so the provider's chunked concurrency does the parallel work. Each
    timeframe is served from the disk cache when fresh and fetched from the
    backend (then stored) on a miss, each code routed to the backend that serves
    its market via *markets* -- codes on the default backend are simply absent
    from the mapping, which the provider reads as "no routing hint".
    A timeframe the backend has no data for reads as ``None``. Returns
    ``code -> [frame_2h, frame_daily, frame_1w, frame_1M]``. Blocking (disk +
    possible network), so the caller runs it off the event loop.
    """
    codes = [m.code for m in pairs]
    # Routing is answered once, by the resolver that read the instrument rows.
    markets = {m.code: m.market for m in pairs if m.market}
    per_freq: list[dict[str, Any]] = []
    for freq in _FREQUENCIES:
        data, _ = provider.fetch(codes, _BARS, freq, markets=markets or None)
        per_freq.append(data)
    return {code: [data.get(code) for data in per_freq] for code in codes}


@job_registry.job(
    name="ma_proximity_scan",
    label="均线靠近度扫描",
    description="扫全市场,在 2h/日线/周线/月线上算 MA20/MA60 偏离度、收敛 bar 数、角度并入库。",
    requires_code=False,
    params=(
        ParamField(
            name="scope_type",
            label="标的类型",
            type="enum",
            options=SCOPE_TYPE_OPTIONS,
            help="只扫某一类标的;留空表示全部已收录标的。",
        ),
        ParamField(
            name="group_id",
            label="分组 ID",
            type="int",
            help="只扫某个自选分组的成员;留空表示不按分组过滤。",
        ),
    ),
)
async def ma_proximity_scan(
    ctx: JobContext,
    _state: dict[str, Any] | None,
    *,
    scope_type: str | None = None,
    group_id: int | None = None,
    codes: list[Any] | None = None,
    **_: Any,
) -> dict[str, Any]:
    cache = get_kline_cache()
    if cache is None:
        # No disk cache configured: there is nothing to read. Surface a disabled
        # marker rather than silently upserting snapshots from empty frames.
        return {
            "state": {"upserted": 0, "skipped": 0, "cache": "disabled"},
            "payload": None,
        }

    universe = await resolve_universe(
        ctx.db, scope_type=scope_type, group_id=group_id, codes=codes
    )

    # The same provider the web / screening path builds: bound to the disk cache,
    # it serves fresh frames from cache and fetches+stores misses, routing each
    # code by market the same way the interactive app does.
    provider = MarketDataProvider(cache=cache)
    workers = auto_workers(ctx.settings.scan_max_workers)

    upserted = 0
    skipped = 0
    # Snapshot the cumulative cache counters now to diff after the loop. High
    # miss rate ⇒ runtime is backend round-trips (cold ETF/futures keys); low
    # miss rate ⇒ it is compute/upsert below, not the cache.
    snap = cache_stats_snapshot(cache)
    for start in range(0, len(universe), _BATCH_SIZE):
        batch = universe[start : start + _BATCH_SIZE]
        frames_by_code = await asyncio.to_thread(_read_batch, provider, batch)
        # Compute every (code, freq) across CPU cores (the compute is GIL-bound,
        # so a process pool), then one bulk upsert + one commit per batch. The
        # worker returns per-frame results in frame order; zip with _FREQUENCIES.
        items = [(m.type, m.code, frames_by_code[m.code]) for m in batch]
        computed = await asyncio.to_thread(map_shards, items, compute_proximity_shard, workers)
        pending: list[tuple[str, str, str, MaProximity]] = []
        for type_value, code, per_frame in computed:
            for freq, prox in zip(_FREQUENCIES, per_frame, strict=True):
                if prox is None:
                    skipped += 1
                    continue
                pending.append((type_value, code, freq, prox))
        upserted += await upsert_ma_proximity_state_many(ctx.db, pending)

    log_cache_stats(
        logger,
        "ma_proximity_scan.cache_stats",
        cache,
        snap,
        universe=len(universe),
        upserted=upserted,
        skipped=skipped,
    )

    return {"state": {"upserted": upserted, "skipped": skipped}, "payload": None}
