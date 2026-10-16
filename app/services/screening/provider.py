"""Market-data provider over the ``core-data`` library (tickflow backend).

Plain instrument codes (e.g. ``"588000"``) are passed straight through;
``core-data`` resolves them to backend symbols internally. Per-code failures are
reported as ``skipped`` rather than raised, so one bad code never fails a run.
"""

from __future__ import annotations

import math
import warnings
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Callable, Protocol

import pandas as pd
import structlog

from core_data import Adjust, Frequency, batch_klines

from app.core.markets import SECTOR_DOMAINS
from app.core import tickflow_admission
from app.core.rate_limit import RateLimiterRegistry, RateLimitUnavailable, get_rate_limiter_registry
from app.core.tickflow_admission import admission_scope
from app.core.timing import log_timing
from app.services.kline.cache import CacheKey, KlineDiskCache

logger = structlog.get_logger(__name__)

# Calendar days spanned by a single bar of each supported frequency. Trading
# days are sparser than calendar days (weekends/holidays), so these are kept
# generous so clustered holidays (Spring Festival / National Day) still yield
# enough bars to satisfy ``min_bars``. Intraday bars use a small per-bar span;
# the ``_MIN_LOOKBACK_DAYS`` floor still guarantees a wide enough window.
_CALENDAR_DAYS_PER_BAR: dict[str, float] = {
    Frequency.MINUTE_1.value: 0.02,
    Frequency.MINUTE_5.value: 0.05,
    Frequency.MINUTE_15.value: 0.15,
    Frequency.MINUTE_30.value: 0.3,
    Frequency.MINUTE_60.value: 0.6,
    Frequency.HOUR_2.value: 1.0,
    Frequency.DAILY.value: 2.0,
    Frequency.WEEKLY.value: 7.5,
    Frequency.MONTHLY.value: 31.0,
}
#: Frequencies the screening pipeline supports, in display order.
SUPPORTED_FREQUENCIES: tuple[str, ...] = (
    Frequency.MINUTE_1.value,
    Frequency.MINUTE_5.value,
    Frequency.MINUTE_15.value,
    Frequency.MINUTE_30.value,
    Frequency.MINUTE_60.value,
    Frequency.HOUR_2.value,
    Frequency.DAILY.value,
    Frequency.WEEKLY.value,
    Frequency.MONTHLY.value,
)
_MIN_LOOKBACK_DAYS = 30
#: Multiplier on the computed lookback span. ``_CALENDAR_DAYS_PER_BAR`` sizes the
#: window to *exactly* ``min_bars``, which leaves no room for holidays or a data
#: gap: a weekly request for 250 bars came back with 263, only 5% clear of the
#: threshold, so one suspended week would drop a long-listed instrument. The
#: slack costs nothing on a cache hit and little on a miss.
_LOOKBACK_SLACK = 1.5
#: Backend serving futures (cn_future*) market domains.
_FUTURES_SOURCE = "nanhua"
#: Backend serving A-share 板块 (sector) domains (cn_industry … cn_sw_l3).
_SECTOR_SOURCE = "tdx"
#: Backup backend for CN equity (ETF / A-share / fund) codes the primary backend
#: cannot serve. Some instruments (e.g. certain LOF funds) have no tickflow data
#: but are carried by tdx.
_CN_EQUITY_FALLBACK_SOURCE = "tdx"
#: Codes per backend request (sub-batch). tickflow serves a batch IN PARALLEL
#: (~5 ms/code; a 50-code request ~0.27 s, barely more than a 5-code request's
#: ~0.08 s), NOT serially — so a larger batch carries ~10x the data per request
#: at ~3x the latency. That is the main lever under tickflow's HARD
#: 120-requests/minute sliding-window limit (per API key): breaching it drops
#: codes as "no data", so chunk_size is paired with the sliding-window rate
#: limiter (see app/core/rate_limit.py) that paces admission under the cap. This
#: is the interactive default; ScreeningService overrides it from settings
#: (screening_fetch_chunk_size). Measured by probes 2026-07-18.
_CHUNK_SIZE = 50
#: Upper bound on concurrent sub-batch requests in flight. Admission is still
#: gated by the rate limiter, so at the cap workers mostly wait on the limiter
#: rather than the pool; this only bounds peak thread count.
_MAX_WORKERS = 8


class _BatchFetch(Protocol):
    def __call__(
        self,
        codes: list[str],
        *,
        freq: str,
        start: datetime,
        adjust: str,
        source: str | None,
        market: str | None = None,
    ) -> dict[str, pd.DataFrame]: ...


def _default_batch_fetch(
    codes: list[str],
    *,
    freq: str,
    start: datetime,
    adjust: str,
    source: str | None,
    market: str | None = None,
) -> dict[str, pd.DataFrame]:
    return batch_klines(
        codes, freq=freq, start=start, adjust=adjust, source=source, market=market
    )


class MarketDataProvider:
    """Fetch daily, forward-adjusted OHLCV for a batch of plain codes."""

    def __init__(
        self,
        source: str = "tickflow",
        adjust: str = Adjust.FORWARD,
        freq: str = Frequency.DAILY.value,
        fetch: _BatchFetch | None = None,
        chunk_size: int = _CHUNK_SIZE,
        max_workers: int = _MAX_WORKERS,
        cache: KlineDiskCache | None = None,
        rate_limiters: RateLimiterRegistry | None = None,
        strict_rate_limit: bool = False,
    ) -> None:
        self._source = source
        # ``strict_rate_limit``: when the shared admission store is unavailable,
        # raise RateLimitUnavailable out of fetch() instead of treating the chunk's
        # codes as skipped. Strategy runs need the failure; screening keeps its
        # per-code failure path (the default).
        self._strict_rate_limit = strict_rate_limit
        self._adjust = adjust
        self._freq = freq
        self._fetch: _BatchFetch | Callable = fetch or _default_batch_fetch
        self._chunk_size = max(1, chunk_size)
        self._max_workers = max(1, max_workers)
        self._cache = cache
        # Default -> the process-wide registry, so every screening/scan provider
        # shares each backend's limiter (matching the per-API-key cap). Each chunk
        # looks up its own source's limiter, so gating is automatic for any
        # backend registered there (tickflow today; tdx/nanhua when added). Tests
        # inject a fresh registry to stay isolated.
        self._rate_limiters = rate_limiters or get_rate_limiter_registry()
        tickflow_admission.install()

    def _lookback_start(self, min_bars: int, freq: str) -> datetime:
        per_bar = _CALENDAR_DAYS_PER_BAR.get(freq, _CALENDAR_DAYS_PER_BAR[Frequency.DAILY.value])
        days = max(_MIN_LOOKBACK_DAYS, math.ceil(min_bars * per_bar * _LOOKBACK_SLACK))
        return datetime.now() - timedelta(days=days)

    def _source_for_market(self, market: str | None) -> str | None:
        """Route a market domain to its backend source, or ``None`` to auto-route.

        * ``cn_future*`` -> nanhua (futures).
        * A-share 板块 domains (``cn_industry`` … ``cn_sw_l3``) -> tdx; these are
          not in the default routing chain, so without this the provider would
          skip board names/codes.
        * ``hk_stock`` / ``us_stock`` -> ``None`` (let core-data route the code
          through its free-backend chain); tickflow does not serve these domains,
          so pinning the default source yields "Does not support domain" and the
          whole screen comes back empty.
        """
        if market and market.startswith("cn_future"):
            return _FUTURES_SOURCE
        if market in SECTOR_DOMAINS:
            return _SECTOR_SOURCE
        if market in ("hk_stock", "us_stock"):
            return None
        return self._source

    def _fallback_source_for_market(self, market: str | None) -> str | None:
        """Backup backend to retry when the primary returns no data, or ``None``.

        Only the CN ETF / A-share / fund bucket (the domains routed to the
        instance default source) falls back — to ``tdx``, which carries
        instruments (e.g. some LOF funds) that the tickflow backend cannot serve.
        Futures, sector boards, and auto-routed HK/US domains have no fallback.
        """
        if self._source_for_market(market) != self._source:
            return None
        if _CN_EQUITY_FALLBACK_SOURCE == self._source:
            return None
        return _CN_EQUITY_FALLBACK_SOURCE

    def fetch(
        self,
        codes: list[str],
        min_bars: int = 60,
        freq: str | None = None,
        *,
        markets: Mapping[str, str] | None = None,
    ) -> tuple[dict[str, pd.DataFrame], list[str]]:
        """Return ``(data, skipped)``.

        ``data`` maps code -> OHLCV DataFrame for codes that resolved with data;
        ``skipped`` lists codes that produced no data. ``freq`` overrides the
        instance default (e.g. ``"1w"`` for weekly bars).

        ``markets`` optionally maps a code to its market domain (e.g.
        ``"cn_future_index"``). Codes are grouped by ``(market, source)`` and each
        group is split into sub-batches of ``chunk_size`` fetched concurrently
        (up to ``max_workers`` in flight), so a mixed futures + equity request is
        split to the right backend and merged. Codes absent from ``markets`` use
        the default source with no market hint.
        """
        if not codes:
            return {}, []

        freq = freq or self._freq
        start = self._lookback_start(min_bars, freq)
        markets = markets or {}

        if self._cache is None:
            data = self._fetch_from_backend(codes, freq, start, markets)
        else:
            data = self._fetch_cached(codes, freq, start, markets)

        data = {code: df for code, df in data.items() if df is not None and not df.empty}
        skipped = [code for code in codes if code not in data]
        return data, skipped

    def fetch_since(
        self,
        codes: list[str],
        start: datetime,
        freq: str,
        *,
        markets: Mapping[str, str] | None = None,
    ) -> tuple[dict[str, pd.DataFrame], list[str]]:
        """Like :meth:`fetch` but from an explicit ``start`` (e.g. today's 00:00 for
        today's one-minute bars), always straight from the backend (never the disk
        cache), with the same routing, fallback and rate limiting."""
        if not codes:
            return {}, []
        data = self._fetch_from_backend(codes, freq, start, markets or {})
        data = {code: df for code, df in data.items() if df is not None and not df.empty}
        skipped = [code for code in codes if code not in data]
        return data, skipped

    def _fetch_cached(
        self,
        codes: list[str],
        freq: str,
        start: datetime,
        markets: Mapping[str, str],
    ) -> dict[str, pd.DataFrame]:
        """Serve fresh frames from the disk cache, fetching only the misses.

        Builds a :class:`CacheKey` per code from its routed source/market plus the
        requested frequency and the provider's adjust mode, then delegates miss
        fetching back to :meth:`_fetch_from_backend` for just the uncached codes.
        """
        adjust = str(self._adjust)
        keys: dict[str, CacheKey] = {
            code: CacheKey(
                # Auto-routed domains (hk/us) fetch with source=None, but the
                # cache's source column is NOT NULL — label them "default", the
                # same convention the chart path uses for multi-backend routes,
                # so HK/US entries share the cache instead of violating the
                # constraint.
                source=self._source_for_market(markets.get(code)) or "default",
                market=markets.get(code),
                code=code,
                freq=freq,
                adjust=adjust,
            )
            for code in codes
        }
        code_by_key = {key: code for code, key in keys.items()}

        def fetch_missing(missing: list[CacheKey]) -> dict[CacheKey, pd.DataFrame | None]:
            miss_codes = [code_by_key[k] for k in missing]
            miss_markets = {c: markets[c] for c in miss_codes if c in markets}
            fetched = self._fetch_from_backend(miss_codes, freq, start, miss_markets)
            return {keys[code]: df for code, df in fetched.items()}

        cached = self._cache.get_many(list(keys.values()), fetch_missing)
        return {code_by_key[key]: df for key, df in cached.items()}

    def _fetch_from_backend(
        self,
        codes: list[str],
        freq: str,
        start: datetime,
        markets: Mapping[str, str],
    ) -> dict[str, pd.DataFrame]:
        """Fetch *codes* straight from the backend(s), grouped + chunked.

        Group codes by ``(market, source)`` so each backend gets the right source,
        then split each group into sub-batches of ``chunk_size`` fetched
        concurrently (up to ``max_workers`` in flight). tickflow serves a batch in
        parallel, so ``chunk_size`` is sized to carry many codes per request; each
        sub-batch is admitted through that source's sliding-window rate limiter
        (``self._rate_limiters``, if registered) so no codes are dropped to a
        backend rate limit and the tdx fallback only fires for codes the primary
        backend genuinely cannot serve.
        """
        if not codes:
            return {}

        groups: dict[tuple[str | None, str], list[str]] = {}
        for code in codes:
            market = markets.get(code)
            key = (market, self._source_for_market(market))
            groups.setdefault(key, []).append(code)

        tasks: list[tuple[str | None, str, list[str]]] = []
        for (market, source), group_codes in groups.items():
            for i in range(0, len(group_codes), self._chunk_size):
                tasks.append((market, source, group_codes[i : i + self._chunk_size]))

        def _fetch_chunk(task: tuple[str | None, str, list[str]]) -> dict[str, pd.DataFrame]:
            market, source, chunk = task
            # Pace any backend that has a registered rate limiter (tickflow's
            # 120/min today) so it never drops codes to its rate limit. Backends
            # with no registered limiter (``get`` returns None) run ungated. Runs
            # in a worker thread (see _run_tasks), so a blocking acquire never
            # stalls the event loop.
            limiter = self._rate_limiters.get(source)
            if limiter is not None:
                try:
                    limiter.acquire()
                except RateLimitUnavailable:
                    if self._strict_rate_limit:
                        raise
                    logger.warning("provider.rate_limit_unavailable", source=source, codes=len(chunk))
                    return {}
                # The admission above pays for the chunk's first HTTP attempt; any
                # further tickflow attempt inside the call (SDK/core-data retries,
                # name lookups) is admitted by the scope (app/core/tickflow_admission.py).
                with admission_scope(limiter) as scope:
                    out = self._fetch(
                        list(chunk), freq=freq, start=start, adjust=self._adjust, source=source, market=market
                    )
                if scope.unavailable is not None:
                    if self._strict_rate_limit:
                        raise scope.unavailable
                    logger.warning("provider.rate_limit_unavailable", source=source, codes=len(chunk))
                return out
            return self._fetch(
                list(chunk),
                freq=freq,
                start=start,
                adjust=self._adjust,
                source=source,
                market=market,
            )

        def _run_tasks(task_list: list[tuple[str | None, str, list[str]]]) -> dict[str, pd.DataFrame]:
            out: dict[str, pd.DataFrame] = {}
            if not task_list:
                return out
            if len(task_list) == 1:
                out.update(_fetch_chunk(task_list[0]))
            else:
                # Per-call pool: scoped to this fetch() so a stuck request
                # only ties up this call's workers, never another concurrent
                # caller's. Torn down on exit; thread-spawn cost is negligible
                # next to the network latency it parallelizes.
                workers = min(self._max_workers, len(task_list))
                with ThreadPoolExecutor(
                    max_workers=workers, thread_name_prefix="mdp-fetch"
                ) as pool:
                    for part in pool.map(_fetch_chunk, task_list):
                        out.update(part)
            return out

        def _fallback_tasks(missing: list[str]) -> list[tuple[str | None, str, list[str]]]:
            fb_groups: dict[tuple[str | None, str], list[str]] = {}
            for code in missing:
                market = markets.get(code)
                fb_source = self._fallback_source_for_market(market)
                if fb_source is None:
                    continue
                fb_groups.setdefault((market, fb_source), []).append(code)
            fb_tasks: list[tuple[str | None, str, list[str]]] = []
            for (market, source), group_codes in fb_groups.items():
                for i in range(0, len(group_codes), self._chunk_size):
                    fb_tasks.append((market, source, group_codes[i : i + self._chunk_size]))
            return fb_tasks

        data: dict[str, pd.DataFrame] = {}
        with warnings.catch_warnings():
            # core-data warns-and-skips failed codes; we surface them as skipped.
            warnings.simplefilter("ignore")
            with log_timing("core_data.fetch", threshold_ms=0, codes=len(codes), freq=freq):
                data.update(_run_tasks(tasks))
                # Retry codes the primary backend could not serve against their
                # backup backend (CN equity -> tdx). Recovered series merge in
                # under the same result/cache key as the primary route. Empty /
                # missing frames count as "not served" (same as fetch()).
                misses = [
                    code
                    for code in codes
                    if (df := data.get(code)) is None or df.empty
                ]
                data.update(_run_tasks(_fallback_tasks(misses)))
        return data
