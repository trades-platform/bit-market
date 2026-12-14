"""Market-data provider over the ``core-data`` library (tickflow backend).

Plain instrument codes (e.g. ``"588000"``) are passed straight through;
``core-data`` resolves them to backend symbols internally. Per-code failures are
reported as ``skipped`` rather than raised, so one bad code never fails a run.
"""

from __future__ import annotations

import math
import re
import warnings
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Protocol

import pandas as pd
import structlog
from core_data import Adjust, Frequency, batch_klines, get_kline
from core_data.config import config as core_data_config
from core_data.errors import BackendError, CodeNotFoundError, CoreDataError, NoAvailableBackendError
from core_data.registry import BackendRegistry, backend_domains
from core_data.resolver import symbol_resolver

from app.core import tickflow_admission
from app.core.markets import SECTOR_DOMAINS
from app.core.rate_limit import (
    AdmissionBudgetExceeded,
    RateLimiterRegistry,
    RateLimitUnavailable,
    get_rate_limiter_registry,
)
from app.core.tickflow_admission import admission_scope
from app.core.timing import log_timing
from app.services.indicators_run_guard import ResponseTooLarge, RunAborted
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


class KlineFetchError(RuntimeError):
    """Every backend tried for one code failed (as opposed to answering empty)."""


def _is_not_found(exc: CoreDataError) -> bool:
    """An unknown code is an answer ("no such instrument"), not a backend fault."""
    if isinstance(exc, CodeNotFoundError):
        return True
    if isinstance(exc, NoAvailableBackendError) and exc.errors:
        return all(
            isinstance(e.original if isinstance(e, BackendError) else e, CodeNotFoundError)
            for e in exc.errors.values()
        )
    return False


def _domain_check(source: str, code: str, market: str) -> bool | None:
    """Whether *source* can prove *code* belongs to *market*'s domain.

    ``True``: the code is in the source's own table for that domain. ``False``: the source
    keeps a table for the domain and the code is not in it -- **an empty table included**
    (tickflow's ``_resolve_code`` would otherwise fall back to its merged cross-universe
    table, and core-data tags the result with the requested domain, so another asset's
    bars would look like the one asked for). ``None``: the source has no such table for
    the domain, so it cannot verify. A table that fails to load raises (that source's
    failure). The table is the backend's memoised one; loading it is the first attempt of
    the current admission.
    """
    backend = BackendRegistry.get(source)
    domain_map = getattr(backend, "_get_domain_code_map", None)
    canonical, domain = symbol_resolver.resolve(code, market)
    if not callable(domain_map) or domain not in backend_domains(backend):
        return None
    return canonical in domain_map(domain)


#: Exchange code prefixes only ever assigned to stocks (SH 60/68, SZ 002/003/300/301, BJ 43/83/87/920),
#: never to an index -- a source that cannot verify a ``cn_index`` request would read them as the stock.
_STOCK_ONLY_CODE = re.compile(r"^(?:60|68|002|003|300|301|43|83|87|920)\d+$")

Identity = tuple[str, str]  # ("verified" | "unverified", short note)


def _identity(verdict: bool | None, source: str | None, market: str | None) -> Identity:
    name = source or "auto"
    if verdict:
        return "verified", f"代码在 {name} 的 {market} 代码表中"
    if verdict is False:
        return "unverified", f"代码不在 {name} 的 {market} 代码表中，数据可能属于其他品种"
    return "unverified", f"数据来自 {name}，按请求域 {market or '默认'} 取数，未能核实品种"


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
        allow_fallback: bool = True,
        admit_at_transport: bool = False,
    ) -> None:
        self._source = source
        # ``strict_rate_limit``: when the shared admission store is unavailable,
        # raise RateLimitUnavailable out of fetch() instead of treating the chunk's
        # codes as skipped. Strategy runs need the failure; screening keeps its
        # per-code failure path (the default).
        self._strict_rate_limit = strict_rate_limit
        # ``allow_fallback``: False disables the CN-equity tdx fallback (used by
        # exchange-mode daily indicator snapshots; design D8).
        self._allow_fallback = allow_fallback
        # ``admit_at_transport``: True skips prepaid per-chunk acquire() and opens
        # admission_scope(limiter, prepaid=0) so every actual HTTP attempt is
        # admitted at transport send time (design D8).
        self._admit_at_transport = admit_at_transport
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
        # Preserve naive local datetime expected by core-data and KlineDiskCache.
        return datetime.now(UTC).astimezone().replace(tzinfo=None) - timedelta(days=days)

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
        if not self._allow_fallback:
            return None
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

    def fetch_one(
        self,
        code: str,
        min_bars: int = 60,
        freq: str | None = None,
        *,
        market: str | None = None,
        strict_market: bool = False,
    ) -> pd.DataFrame | None:
        """One code, keeping the difference between "empty" and "failed".

        :meth:`fetch` is best-effort -- core-data warns-and-skips a failed code, so
        a backend outage and a code with no bars both come back as ``skipped``.
        A single-instrument caller must tell them apart, so this asks core-data's
        single-code ``get_kline`` one backend at a time along the same route as
        :meth:`fetch`: the market's primary source through its rate limiter
        (strict: an unreachable admission store fails), then the CN-equity
        fallback; an auto-routed market (``hk_stock`` / ``us_stock``) walks
        core-data's route for the domain source by source, so an empty first
        source does not hide a later one with bars. Returns the frame; ``None``
        when some backend answered and none had bars (or the code is unknown);
        raises :class:`KlineFetchError` when every attempted backend failed.

        ``strict_market``: the caller named ``market`` explicitly, so a backend
        that would resolve the code in another domain (tickflow falls back to its
        cross-universe table when the requested universe lacks the code -- e.g.
        stock ``600519`` asked as ``cn_index``) counts as "not found there"
        instead of returning another instrument's bars (see :func:`_domain_check`;
        an empty domain table is a miss too). A backend without a domain table is
        trusted, except that a stock-only code prefix is never read as a
        ``cn_index``. A returned frame carries ``attrs["identity"]`` =
        ``("verified" | "unverified", note)``: verified only when the serving
        source's domain table holds the code.
        Admission is prepaid per attempted source, as in :meth:`fetch`, so an
        attempt that ends before any HTTP (unknown code, backend init failure,
        domain mismatch) still spends one unit of the shared budget. No cache.
        """
        freq = freq or self._freq
        start = self._lookback_start(min_bars, freq)
        failures: list[str] = []
        answered = False
        for source in self._one_code_sources(code, market):
            try:
                df = self._get_one(code, freq, start, source, market, strict_market)
            except (RunAborted, AdmissionBudgetExceeded):
                raise
            except RateLimitUnavailable as exc:
                failures.append(f"{source or 'auto'}: {exc}")
                continue
            except CoreDataError as exc:
                if _is_not_found(exc):
                    answered = True
                else:
                    failures.append(str(exc))
                continue
            except Exception as exc:  # noqa: BLE001 - any backend fault is this code's failure
                failures.append(f"{source or 'auto'}: {type(exc).__name__}: {exc}")
                continue
            answered = True
            if df is not None and not df.empty:
                return df
        if answered or not failures:
            return None
        raise KlineFetchError("; ".join(failures))

    def _one_code_sources(self, code: str, market: str | None) -> list[str | None]:
        primary = self._source_for_market(market)
        if primary is None:
            try:
                _, domain = symbol_resolver.resolve(code, market)
                route = list(core_data_config.get_route(domain))
            except Exception:  # noqa: BLE001 - let get_kline report the unresolvable code
                route = []
            return list(route) or [None]
        sources: list[str | None] = [primary]
        if (fallback := self._fallback_source_for_market(market)) is not None:
            sources.append(fallback)
        return sources

    def _get_one(
        self, code: str, freq: str, start: datetime, source: str | None, market: str | None, strict: bool
    ) -> pd.DataFrame | None:
        def call() -> pd.DataFrame | None:
            verdict: bool | None = None
            if strict and source and market:
                verdict = _domain_check(source, code, market)
                if verdict is False:
                    raise CodeNotFoundError(code)
                if verdict is None and market == "cn_index" and _STOCK_ONLY_CODE.match(code):
                    raise CodeNotFoundError(code)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                df = get_kline(code, freq, market=market, start=start, adjust=self._adjust, source=source)
            if df is not None and not df.empty:
                if not strict and source and market:
                    try:  # a label only: the lenient path's behaviour is unchanged
                        verdict = _domain_check(source, code, market)
                    except Exception:  # noqa: BLE001
                        verdict = None
                df.attrs["identity"] = _identity(verdict, source, market)
            return df

        limiter = self._rate_limiters.get(source) if source else None
        if limiter is None:
            return call()
        if self._admit_at_transport:
            with admission_scope(limiter, prepaid=0) as scope:
                df = call()
            if scope.fatal_error is not None:
                raise scope.fatal_error
            if scope.oversized is not None:
                raise scope.oversized
            if scope.unavailable is not None:
                raise scope.unavailable
            return df
        limiter.acquire()
        with admission_scope(limiter) as scope:
            df = call()
        if scope.fatal_error is not None:
            raise scope.fatal_error
        if scope.unavailable is not None:
            raise scope.unavailable
        return df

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
                if self._admit_at_transport:
                    # Transport-time admission (design D8): no prepaid acquire before
                    # calling core-data; every real HTTP send (including the first)
                    # acquires via tickflow_admission._AdmittedHttp.
                    try:
                        with admission_scope(limiter, prepaid=0) as scope:
                            out = self._fetch(
                                list(chunk),
                                freq=freq,
                                start=start,
                                adjust=self._adjust,
                                source=source,
                                market=market,
                            )
                    except ResponseTooLarge as exc:
                        logger.warning(
                            "provider.response_too_large",
                            source=source,
                            codes=len(chunk),
                            error=str(exc),
                        )
                        return {}
                    except RateLimitUnavailable:
                        if self._strict_rate_limit:
                            raise
                        logger.warning(
                            "provider.rate_limit_unavailable", source=source, codes=len(chunk)
                        )
                        return {}
                    if scope.fatal_error is not None:
                        raise scope.fatal_error
                    if scope.oversized is not None:
                        logger.warning(
                            "provider.response_too_large",
                            source=source,
                            codes=len(chunk),
                            error=str(scope.oversized),
                        )
                        return {}
                    if scope.unavailable is not None:
                        if self._strict_rate_limit:
                            raise scope.unavailable
                        logger.warning(
                            "provider.rate_limit_unavailable", source=source, codes=len(chunk)
                        )
                    return out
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
                if self._allow_fallback:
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
