from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel

from core_data import batch_klines as fetch_klines_batch
from core_data.types import resolve_time_range
from core_data import config as core_data_config
from core_data import get_kline as fetch_kline
from core_data import get_members as fetch_members
from core_data import get_quote as fetch_quote

from app.core.auth import get_current_user
from app.core.config import get_settings
from app.core.fetch_gates import nanhua_fetch_gate as _nanhua_fetch_gate
from app.core.markets import SECTOR_DOMAINS as _SECTOR_DOMAINS
from app.core.timing import log_timing
from app.models.user import User
from app.services.kline import (
    ChartPayload,
    IndicatorConfig,
    RangeStats,
    TrendConfig,
    analyze_range,
    render_image,
    to_payload,
)
from app.services.kline.relative_strength import attach_rs, rs_will_attach, warmup_fetch_start
from app.services.kline.trendline import attach_trendlines

import asyncio
import math
import threading
import time

from functools import lru_cache

import pandas as pd
import structlog

router = APIRouter(prefix="/market", tags=["market"])

logger = structlog.get_logger(__name__)


@lru_cache(maxsize=1)
def _tdx_fetch_gate() -> threading.Semaphore:
    """Per-process cap on concurrent TDX (板块) batch fetches.

    The chart wall pumps up to ~3 parallel batch requests; each fans out ~5 TDX
    workers (``core_data``'s tdx ``batch_klines``) against a small connection
    pool (default 3). Without a cap the slow paginated intraday board fetches
    saturate the pool and time out, leaving some periods' cells empty — the same
    shape as the nanhua WebSocket saturation. Same threadpool/gate rationale.
    """
    limit = max(1, get_settings().tdx_max_concurrent_fetches)
    return threading.Semaphore(limit)

# Market domains core-data is configured to route (see ``configure_market_data``
# in ``app.main``). A caller-supplied ``market`` must be one of these.
_VALID_MARKETS = frozenset(
    {
        "cn_stock",
        "cn_index",
        "cn_fund",
        "cn_etf",
        "hk_stock",
        "us_stock",
        "cn_future",
        "cn_future_index",
        "cn_future_continuous",
        "cn_future_main",
    }
)

# Per-domain backend routing lives in ``configure_market_data`` (app.main):
# sector boards (``_SECTOR_DOMAINS``) -> tdx, futures -> nanhua, CN/HK/US ->
# the free-backend chain. The endpoints below pass ``market`` and let core-data
# route, except where a concurrency gate is needed.


def _load_ohlc(symbol: str, interval: str = "1d", start: str = "-1y", market: str | None = None):
    """Fetch real OHLCV data for a symbol via core-data.

    When ``market`` is supplied by the caller (e.g. the futures view sends a
    ``cn_future_*`` domain) it is validated against the known routing domains and
    forwarded to core-data so the request hits the right backend; the per-domain
    backend chain is configured in ``configure_market_data`` (futures -> nanhua,
    A-share 板块 -> tdx, CN/HK/US -> the free-backend chain), so no explicit
    source is passed here except where a concurrency gate is needed. A board is
    addressed by name (e.g. ``半导体``) or numeric code (``881319``), and the
    resolver maps the name correctly only when ``market`` is the sector domain.
    """
    if market:
        if market not in _VALID_MARKETS and market not in _SECTOR_DOMAINS:
            raise HTTPException(status_code=422, detail=f"unsupported market '{market}'")
        if market.startswith("cn_future"):
            # nanhua multiplexes every request over one WebSocket; cap the
            # multi-interval fan-out so the slowest paginated query doesn't time
            # out behind its siblings on a thin uplink. Routing resolves
            # cn_future -> nanhua, so no explicit source is needed.
            with _nanhua_fetch_gate():
                return fetch_kline(symbol, interval, market=market, start=start)
        # Sector boards (-> tdx) and CN/HK/US equities route via the route table.
        return fetch_kline(symbol, interval, market=market, start=start)
    return fetch_kline(symbol, interval, start=start)


def _load_ohlc_batch(
    codes: list[str], interval: str, start: str, market: str | None
) -> dict:
    """Fetch OHLCV for many codes that share one ``market`` in a single call.

    Routes through core-data's ``batch_klines`` so backends with a native batch
    API (e.g. tickflow) collapse the whole group into one round-trip instead of
    one HTTP request per code; backends without one fall back to a concurrent
    per-code fetch internally. Codes the backend can't return are simply absent
    from the result dict (caller renders them as a null image). ``market`` is
    assumed pre-validated by the caller.
    """
    if not market:
        return fetch_klines_batch(codes, interval, start=start)
    # Sector boards route to tdx; gate the batch fetch so the chart wall's
    # concurrent fan-out doesn't saturate the small tdx connection pool (see
    # _tdx_fetch_gate). Futures (-> nanhua) and CN/HK/US equities route via the
    # route table, ungated here.
    if market in _SECTOR_DOMAINS:
        with _tdx_fetch_gate():
            return fetch_klines_batch(codes, interval, market=market, start=start)
    return fetch_klines_batch(codes, interval, market=market, start=start)


def _load_and_build(
    symbol: str,
    interval: str,
    start: str,
    market: str | None,
    config: IndicatorConfig,
) -> ChartPayload:
    """Fetch OHLCV then build the chart payload, timing each phase separately.

    Emits one ``op="market.kline.payload"`` timing line carrying ``fetch_ms``
    (upstream core-data fetch) and ``build_ms`` (indicator computation +
    serialisation) so deployed logs reveal where a slow single-chart request
    spends its time. Logged at ``info`` unconditionally (``threshold_ms=0``)
    while diagnosing; raise the threshold once the split is understood.
    """
    with log_timing(
        "market.kline.payload",
        threshold_ms=0,
        symbol=symbol,
        interval=interval,
        market=market,
    ) as span:
        # One deep fetch when RS will run: the warmup anchor extends the
        # fetch behind the view; the payload is sliced back to the view and
        # the whole frame feeds RS (fetch once, slice twice — rs-latency D3).
        deep_start: datetime | None = None
        view_floor: datetime | None = None
        if rs_will_attach(symbol, market, interval, config.rs):
            view_start = resolve_time_range(start, None)[0]
            deep_start = warmup_fetch_start(interval, market, view_start, config.rs.window)
            view_floor = view_start.replace(hour=0, minute=0, second=0, microsecond=0)

        t = time.perf_counter()
        df = _load_ohlc(symbol, interval, deep_start if deep_start else start, market)
        span["fetch_ms"] = round((time.perf_counter() - t) * 1000)
        span["bars"] = int(len(df)) if df is not None else 0

        t = time.perf_counter()
        view_df = df
        if deep_start is not None and df is not None and len(df.index) and df.index[0] < view_floor:
            # Slice the deep frame back to the view window. The boundary is
            # day-floored: backends disagree on time-of-day comparisons, and
            # an extra head bar is harmless where a missing day is not. A
            # slice that empties the frame (everything the source returned
            # predates the view — possible with capped or stale upstreams)
            # falls back to the whole frame: a full-chart payload beats an
            # empty one.
            sliced = df[df.index >= view_floor]
            if len(sliced):
                view_df = sliced
        payload = to_payload(symbol, view_df, config)
        # RS sub-panel: computed on demand against benchmark indices, for
        # daily/weekly/monthly CN-listed charts with rs enabled; attaches in
        # place and degrades to "no series" on any failure so the chart itself
        # is unaffected. The deep frame is handed in so the stock's bars are
        # fetched exactly once.
        attach_rs(payload, symbol, interval, market, config.rs, stock_df=df)
        # Trendlines: geometric detection on the view's bars, riding the
        # indicator channels; same degrade-to-nothing failure posture.
        attach_trendlines(payload, view_df, interval, config.trend)
        span["build_ms"] = round((time.perf_counter() - t) * 1000)
    return payload


@router.post("/kline/{symbol}/payload", response_model=ChartPayload)
def post_kline_payload(
    symbol: str,
    config: IndicatorConfig,
    interval: str = "1d",
    start: str = "-1y",
    market: str | None = None,
) -> ChartPayload:
    """K-line payload computed for a caller-supplied indicator configuration.

    ``def`` (not ``async``): the fetch + indicator computation is synchronous
    and CPU/IO-bound, so it must run in the threadpool to avoid blocking the
    event loop while the chart page fetches several intervals in parallel.
    """
    return _load_and_build(symbol, interval, start, market, config)


@router.post("/kline/{symbol}/indicators")
def post_kline_indicators(
    symbol: str,
    config: IndicatorConfig,
    interval: str = "1d",
    start: str = "-1y",
    market: str | None = None,
) -> dict:
    """Indicator series only (no OHLC) for fast parameter updates.

    ``def`` (not ``async``) so the synchronous indicator computation runs in
    the threadpool rather than blocking the event loop.
    """
    payload = _load_and_build(symbol, interval, start, market, config)
    return {
        "indicators": payload.indicators,
        "indicator_map": payload.indicator_map,
        "indicator_styles": {k: v.model_dump() for k, v in payload.indicator_styles.items()},
        "sub_panels": payload.sub_panels,
    }


@router.get("/kline/{symbol}/image")
def get_kline_image(
    symbol: str,
    volume: bool = True,
    interval: str = "1d",
    trend: bool = False,
    market: str | None = None,
) -> Response:
    """Static PNG of the candlestick chart.

    ``def`` (not ``async``): matplotlib rendering is blocking CPU work and runs
    in the threadpool.
    """
    config = IndicatorConfig(volume=volume, trend=TrendConfig(enabled=trend))
    png = render_image(
        _load_ohlc(symbol, interval, market=market), config, title=symbol, interval=interval
    )
    return Response(content=png, media_type="image/png")


class BatchImageSymbol(BaseModel):
    code: str
    market: str | None = None


class BatchImageRequest(BaseModel):
    symbols: list[BatchImageSymbol]
    config: IndicatorConfig = IndicatorConfig()
    interval: str = "1d"
    start: str = "-1y"


class BatchPayloadEntry(BaseModel):
    code: str
    payload: ChartPayload | None


class BatchPayloadResponse(BaseModel):
    payloads: list[BatchPayloadEntry]


@router.post("/kline/payloads", response_model=BatchPayloadResponse)
async def post_kline_payloads(body: BatchImageRequest) -> BatchPayloadResponse:
    """Engine-neutral chart payloads for many symbols in one request.

    The client-rendered image wall fetches data here instead of server-rendered
    PNGs: one batched ``batch_klines`` call per market group, then ``to_payload``
    builds each symbol's OHLC + indicator series for lightweight-charts to draw
    in the browser. Moving rendering to the client removes the server-side
    matplotlib bottleneck entirely while keeping a single round-trip per chunk.
    Routing matches the single ``/payload`` endpoint, so the wall stays visually
    identical to the interactive chart. Per-symbol failures yield a null payload.
    """
    # Validate markets up front so a bad value is a clean 422 (not a null cell).
    for market in {s.market for s in body.symbols if s.market}:
        if market not in _VALID_MARKETS and market not in _SECTOR_DOMAINS:
            raise HTTPException(status_code=422, detail=f"unsupported market '{market}'")

    # Group codes by market so each domain is fetched in a single batched call.
    groups: dict[str | None, list[str]] = {}
    for sym in body.symbols:
        groups.setdefault(sym.market, []).append(sym.code)

    def build_group(market: str | None, codes: list[str]) -> dict[str, ChartPayload]:
        # Fetch + indicator computation are CPU/IO bound; run off the event loop.
        try:
            batch = _load_ohlc_batch(codes, body.interval, body.start, market)
        except Exception:
            logger.debug(
                "market.kline.payloads.fetch_failed", market=market, codes=codes, exc_info=True
            )
            return {}
        out: dict[str, ChartPayload] = {}
        for code, df in batch.items():
            if df is None or getattr(df, "empty", True):
                continue
            try:
                payload = to_payload(code, df, body.config)
                # Unlike RS (single-chart only), trendlines serve every chart
                # surface — the wall fetches here, so attach in the batch path.
                attach_trendlines(payload, df, body.interval, body.config.trend)
                out[code] = payload
            except Exception:
                logger.debug("market.kline.payloads.build_failed", code=code, exc_info=True)
                continue
        return out

    t0 = time.perf_counter()
    built: dict[str, ChartPayload] = {}
    for part in await asyncio.gather(
        *(asyncio.to_thread(build_group, m, c) for m, c in groups.items())
    ):
        built.update(part)
    build_ms = (time.perf_counter() - t0) * 1000

    payloads = [BatchPayloadEntry(code=s.code, payload=built.get(s.code)) for s in body.symbols]
    logger.info(
        "market.kline.payloads",
        symbols=len(body.symbols),
        groups=len(groups),
        built=sum(1 for p in payloads if p.payload is not None),
        build_ms=round(build_ms),
    )
    return BatchPayloadResponse(payloads=payloads)


class RangeRequest(BaseModel):
    """Inclusive datetime bounds for an interval-statistics query."""

    start: str | None = None
    end: str | None = None


@router.post("/kline/{symbol}/analysis", response_model=RangeStats)
def post_kline_analysis(
    symbol: str, body: RangeRequest, market: str | None = None
) -> RangeStats:
    """Interval statistics for the ``[start, end]`` slice of a symbol's series.

    ``def`` (not ``async``) so the synchronous fetch + analysis runs in the
    threadpool instead of blocking the event loop.
    """
    return analyze_range(_load_ohlc(symbol, market=market), body.start, body.end)


class QuoteSnapshot(BaseModel):
    symbol: str
    name: str | None = None
    price: float | None = None
    change: float | None = None
    change_pct: float | None = None
    prev_close: float | None = None
    timestamp: str | None = None


class QuoteResponse(BaseModel):
    # Keyed by the web code the client supplied; unresolvable symbols are absent.
    quotes: dict[str, QuoteSnapshot]


class MemberItem(BaseModel):
    code: str
    name: str
    weight: float | None = None


class MembersResponse(BaseModel):
    code: str
    market: str
    members: list[MemberItem]


def _clean(value):
    """Coerce a pandas/numpy scalar into a JSON-safe value (NaN -> None)."""
    if value is None:
        return None
    try:
        if isinstance(value, float) and math.isnan(value):
            return None
    except (TypeError, ValueError):
        pass
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value


def _series_to_snapshot(symbol: str, series) -> QuoteSnapshot:
    def num(field):
        raw = _clean(series.get(field))
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    name = _clean(series.get("name"))
    ts = _clean(series.get("timestamp"))
    # The tencent HK/US quote schema reports the last price as ``close`` and the
    # day's move as ``ratio`` (percent) instead of the standardized
    # ``price``/``change_pct`` fields the A-share path provides. Fall back to them
    # so these markets aren't dropped by the ``price is not None`` filter and the
    # snapshot still carries a usable price and change.
    price = num("price")
    if price is None:
        price = num("close")
    change_pct = num("change_pct")
    if change_pct is None:
        change_pct = num("ratio")
    return QuoteSnapshot(
        symbol=symbol,
        name=str(name) if name is not None else None,
        price=price,
        change=num("change"),
        change_pct=change_pct,
        prev_close=num("prev_close"),
        timestamp=str(ts) if ts is not None else None,
    )


def _snapshot_from_frame(symbol: str, batch: pd.DataFrame) -> QuoteSnapshot | None:
    """Extract a priced snapshot for ``symbol`` from a ``get_quote`` frame.

    Returns ``None`` when the symbol is absent or the backend row carries no
    usable price (so callers can treat it as still-missing).
    """
    if symbol not in batch.index:
        return None
    row = batch.loc[symbol]
    # Defensive: a duplicated index can return a DataFrame; keep the first row.
    if isinstance(row, pd.DataFrame):
        if row.empty:
            return None
        row = row.iloc[0]
    snap = _series_to_snapshot(symbol, row)
    return snap if snap.price is not None else None


def _fallback_backends(
    symbols: list[str], market: str | None, source: str | list[str] | None
) -> list[str]:
    """Ordered backend names to retry for symbols the primary fetch missed.

    core-data's batch quote path stops at the first backend that returns without
    error, even if that backend only served *some* of the requested symbols; the
    rest are silently dropped rather than retried against the next backend. To
    recover them we replay the per-domain route chain here, one backend at a
    time, so a later backend can fill what the first one skipped.

    * ``source`` a list  -> that explicit chain (e.g. hk/us tencent->tdx->baidu).
    * ``source`` a str   -> single pinned backend; nothing left to fall back to.
    * ``source`` ``None`` -> the configured route(s) for the relevant domain(s):
      the ``market`` override when given, else the domain resolved per symbol.
    """
    if isinstance(source, str):
        return []
    if isinstance(source, list):
        return list(source)

    domains: list[str] = []
    if market:
        domains.append(market)
    else:
        try:
            from core_data.resolver import symbol_resolver
        except Exception:
            symbol_resolver = None  # type: ignore[assignment]
        if symbol_resolver is not None:
            for symbol in symbols:
                try:
                    _, domain = symbol_resolver.resolve(symbol, None)
                except Exception:
                    continue
                if domain not in domains:
                    domains.append(domain)

    chain: list[str] = []
    for domain in domains:
        for backend in core_data_config.get_route(domain):
            if backend not in chain:
                chain.append(backend)
    return chain


def _fill_missing_quotes(
    missing: list[str],
    market: str | None,
    source: str | list[str] | None,
    quotes: dict[str, QuoteSnapshot],
) -> None:
    """Recover missing symbols by replaying the route chain backend-by-backend.

    Mutates ``quotes`` in place, adding any symbol a later backend can price.
    Blocking; run under a thread from the async endpoint.
    """
    remaining = [s for s in missing if s not in quotes]
    if not remaining:
        return
    for backend in _fallback_backends(remaining, market, source):
        if not remaining:
            break
        try:
            batch = fetch_quote(remaining, market=market, source=backend)
        except Exception:
            logger.debug(
                "market.quote.fallback_failed",
                backend=backend,
                symbols=remaining,
                exc_info=True,
            )
            continue
        if not isinstance(batch, pd.DataFrame) or batch.empty:
            continue
        for symbol in list(remaining):
            snap = _snapshot_from_frame(symbol, batch)
            if snap is not None:
                quotes[symbol] = snap
        remaining = [s for s in remaining if s not in quotes]


def _fetch_quote_call(
    symbols: str | list[str],
    market: str | None,
    source: str | list[str] | None,
):
    """Call ``core_data.get_quote``, gating sector batches on the TDX semaphore."""
    if market in _SECTOR_DOMAINS:
        with _tdx_fetch_gate():
            return fetch_quote(symbols, market=market, source=source)
    return fetch_quote(symbols, market=market, source=source)


@router.get("/quote", response_model=QuoteResponse)
async def get_quote_snapshot(
    symbols: list[str] = Query(..., description="Web-coded symbols to snapshot"),
    market: str | None = None,
    _: User = Depends(get_current_user),
) -> QuoteResponse:
    """Current-price snapshot for one or more web-coded symbols.

    Real codes are resolved internally and served via the core-data chain. This
    is the remote fallback the portfolio TUI uses when no local backend can serve
    a quote. Symbols that cannot be resolved or have no available backend are
    omitted from the result rather than failing the whole request.
    """
    if market and market not in _VALID_MARKETS and market not in _SECTOR_DOMAINS:
        raise HTTPException(status_code=422, detail=f"unsupported market '{market}'")
    if market and market.startswith("cn_future"):
        source = "nanhua"
    elif market in _SECTOR_DOMAINS:
        # Sector boards are TDX-only; pinning avoids replaying the route chain
        # in _fill_missing_quotes when a board has no live quote.
        source = "tdx"
    elif market in ("hk_stock", "us_stock"):
        # tencent is the only free backend that serves a usable hk/us quote
        # (name + last close); tdx returns nothing for these domains on quote, so
        # pin a tencent-first source for THIS call. core-data routes per-domain
        # across all ops and tencent is bad at hk/us K-lines (screening charts),
        # so we must not reorder the shared domain route.
        source = ["tencent", "tdx", "baidu"]
    else:
        source = None

    quotes: dict[str, QuoteSnapshot] = {}

    def fetch_one(symbol: str) -> QuoteSnapshot | None:
        try:
            series = _fetch_quote_call(symbol, market=market, source=source)
        except Exception:
            logger.debug("market.quote.fetch_failed", symbol=symbol, exc_info=True)
            return None
        snap = _series_to_snapshot(symbol, series)
        if snap.price is None:
            return None
        return snap

    # Prefer core-data's batch path: newer versions route by domain and use
    # backend batch capabilities when available.
    try:
        batch = await asyncio.to_thread(_fetch_quote_call, symbols, market, source)
    except Exception:
        logger.debug("market.quote.batch_failed", symbols=symbols, exc_info=True)
        batch = None

    used_batch = isinstance(batch, pd.DataFrame) and not batch.empty
    if used_batch:
        for symbol in symbols:
            snap = _snapshot_from_frame(symbol, batch)
            if snap is not None:
                quotes[symbol] = snap
    else:
        # Fallback for older/partial core-data behavior (and sector board names,
        # which TDX resolves to numeric codes internally so core-data's batch
        # alignment discards them).
        results = await asyncio.gather(
            *(asyncio.to_thread(fetch_one, s) for s in symbols)
        )
        quotes = {s: snap for s, snap in zip(symbols, results) if snap is not None}

    # Recover symbols the primary fetch missed by replaying the route chain one
    # backend at a time (core-data stops at the first non-erroring backend even
    # when it only served part of the batch). For sector domains, TDX's batch
    # alignment only matches numeric board codes, so when the batch path served
    # some symbols, recover any non-numeric board names individually.
    missing = [s for s in symbols if s not in quotes]
    if missing:
        if market in _SECTOR_DOMAINS:
            if used_batch:
                named = [s for s in missing if not s.isdigit()]
                if named:
                    named_results = await asyncio.gather(
                        *(asyncio.to_thread(fetch_one, s) for s in named)
                    )
                    for s, snap in zip(named, named_results):
                        if snap is not None:
                            quotes[s] = snap
        else:
            await asyncio.to_thread(_fill_missing_quotes, missing, market, source, quotes)
        recovered = sum(1 for s in missing if s in quotes)
    else:
        recovered = 0

    logger.info(
        "market.quote",
        requested=len(symbols),
        returned=len(quotes),
        recovered=recovered,
    )
    return QuoteResponse(quotes=quotes)


@router.get("/members/{code}", response_model=MembersResponse)
async def get_constituents(
    code: str,
    market: str = "cn_etf",
    _: User = Depends(get_current_user),
) -> MembersResponse:
    """Top constituents for an ETF, A-share index, or 板块 via core-data.

    The source backend is chosen per market:

    * ``cn_etf``   -> eastmoney (disclosed heavy holdings, with weights).
    * ``cn_index`` -> TDX first, eastmoney as fallback. TDX serves the indices
      it recognises (SH/SZ boards) returning the top-50 constituents without
      weights; an index TDX doesn't support (e.g. 北证50 / BJ) falls through
      to eastmoney, which returns the full constituent set, typically with
      weights (eastmoney's weight coverage varies by index).
    * ``cn_industry`` / ``cn_concept`` / ``cn_strategy`` / ``cn_sw_l1`` /
      ``cn_sw_l2`` / ``cn_sw_l3`` -> TDX only (板块 domains). When ``code``
      equals the domain it lists every board in that category (each member's
      ``code``/``name`` is the board name, e.g. ``半导体``); when ``code`` is a
      board name it returns that board's 成分股 (constituent A-shares). Board
      name <-> numeric-code resolution happens inside TDX's board-name cache.

    TDX resolves a ``cn_index`` by name (e.g. ``科创50``) or code (e.g.
    ``000688``) equivalently. An unavailable/empty result returns an empty
    member list rather than a 5xx, so one bad code never fails the request.
    """
    if market == "cn_etf":
        source = "eastmoney"
    elif market == "cn_index":
        source = ["tdx", "eastmoney"]
    elif market in _SECTOR_DOMAINS:
        source = None  # routing resolves sector domains -> tdx
    else:
        raise HTTPException(
            status_code=422,
            detail=(
                "only market=cn_etf, cn_index or a 板块 domain "
                f"({', '.join(sorted(_SECTOR_DOMAINS))}) is supported"
            ),
        )
    try:
        df = await asyncio.to_thread(
            fetch_members, code, market=market, source=source
        )
    except Exception:
        logger.debug("market.members.fetch_failed", code=code, exc_info=True)
        return MembersResponse(code=code, market=market, members=[])
    members: list[MemberItem] = []
    if df is not None and not getattr(df, "empty", True):
        for _, row in df.iterrows():
            weight = _clean(row.get("weight"))
            members.append(
                MemberItem(
                    code=str(row.get("code", "")).strip(),
                    name=str(row.get("name", "")).strip(),
                    weight=float(weight) if weight is not None else None,
                )
            )
    return MembersResponse(code=code, market=market, members=members)

