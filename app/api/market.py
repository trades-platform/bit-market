from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel

from core_data import Adjust
from core_data import batch_klines as fetch_klines_batch
from core_data import config as core_data_config
from core_data import get_kline as fetch_kline
from core_data import get_members as fetch_members
from core_data import get_quote as fetch_quote

from app.core.auth import get_current_user
from app.core.config import get_settings
from app.core.markets import SECTOR_DOMAINS as _SECTOR_DOMAINS
from app.core.timing import log_timing
from app.models.user import User
from app.services.kline import (
    ChartPayload,
    IndicatorConfig,
    RangeStats,
    analyze_range,
    render_image,
    to_payload,
)
from app.services.kline.cache import CacheKey, get_kline_cache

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
def _nanhua_fetch_gate() -> threading.Semaphore:
    """Per-process cap on concurrent nanhua fetches (see settings docstring).

    Built once from settings. ``def`` handlers run in Starlette's threadpool, so
    a plain ``threading`` semaphore is the right primitive to throttle the
    multi-interval fan-out before it saturates nanhua's single WebSocket.
    """
    limit = max(1, get_settings().nanhua_max_concurrent_fetches)
    return threading.Semaphore(limit)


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
# route, except where an explicit source label is needed (the K-line disk cache)
# or a concurrency gate.


def _cache_source(market: str | None) -> str:
    """Cache-key source label, derived from the route table so it tracks how the
    fetch is actually routed. Single-backend routes (板块 -> tdx, futures ->
    nanhua) use that backend; multi-backend / default routes share ``"default"``
    (the cache deliberately doesn't distinguish backends within the chain)."""
    if not market:
        return "default"
    chain = core_data_config.get_route(market)
    return chain[0] if len(chain) == 1 else "default"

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


def _load_ohlc_batch_cached(
    codes: list[str], interval: str, start: str, market: str | None
) -> dict:
    """Batch fetch via the K-line disk cache when enabled, else straight through.

    Serves fresh frames from the cache and routes only the misses to
    ``_load_ohlc_batch``. The cache key uses the request's interval (frequency)
    and the routed source; ``start`` is intentionally not part of the key (the
    cache does no window matching). The realtime single-chart path does not use
    this helper.
    """
    cache = get_kline_cache()
    if cache is None:
        return _load_ohlc_batch(codes, interval, start, market)

    # Source label for the cache key, derived from the route table (matches how
    # _load_ohlc_batch actually routes): single-backend -> that backend, else
    # "default". Keeps sector/futures entries aligned with the screening provider.
    source = _cache_source(market)
    # Match the screening provider's adjust label so both paths share entries.
    # core-data already fetches forward-adjusted bars by default, so this only
    # corrects the cache key (no change to the fetched data).
    adjust = str(Adjust.FORWARD)
    keys: dict[str, CacheKey] = {
        code: CacheKey(
            source=source, market=market, code=code, freq=interval, adjust=adjust
        )
        for code in codes
    }
    code_by_key = {key: code for code, key in keys.items()}

    def fetch_missing(missing: list[CacheKey]) -> dict[CacheKey, object]:
        miss_codes = [code_by_key[k] for k in missing]
        fetched = _load_ohlc_batch(miss_codes, interval, start, market)
        return {keys[code]: df for code, df in fetched.items()}

    cached = cache.get_many(list(keys.values()), fetch_missing)
    return {code_by_key[key]: df for key, df in cached.items()}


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
        t = time.perf_counter()
        df = _load_ohlc(symbol, interval, start, market)
        span["fetch_ms"] = round((time.perf_counter() - t) * 1000)
        span["bars"] = int(len(df)) if df is not None else 0

        t = time.perf_counter()
        payload = to_payload(symbol, df, config)
        span["build_ms"] = round((time.perf_counter() - t) * 1000)
    return payload


@router.get("/kline/{symbol}", response_model=ChartPayload)
def get_kline(
    symbol: str, interval: str = "1d", start: str = "-1y", market: str | None = None
) -> ChartPayload:
    """Engine-neutral K-line payload with default indicators (volume on).

    Declared ``def`` (not ``async``) so Starlette runs this synchronous,
    CPU/IO-bound work in the threadpool; an ``async def`` here would block the
    event loop for the whole fetch + indicator computation, serialising the
    chart page's concurrent multi-interval fan-out.
    """
    return _load_and_build(symbol, interval, start, market, IndicatorConfig())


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
def get_kline_image(symbol: str, volume: bool = True, market: str | None = None) -> Response:
    """Static PNG of the candlestick chart.

    ``def`` (not ``async``): matplotlib rendering is blocking CPU work and runs
    in the threadpool.
    """
    config = IndicatorConfig(volume=volume)
    png = render_image(_load_ohlc(symbol, market=market), config, title=symbol)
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
            batch = _load_ohlc_batch_cached(codes, body.interval, body.start, market)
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
                out[code] = to_payload(code, df, body.config)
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


class BatchKlineRequest(BaseModel):
    symbols: list[BatchImageSymbol]
    interval: str = "1d"
    start: str = "-1y"


class RawKline(BaseModel):
    # Raw OHLCV in the same neutral array shape the single GET /kline endpoint
    # emits, but without computed indicators — exactly what the TUI parses.
    code: str
    dates: list[str]
    open: list[float]
    high: list[float]
    low: list[float]
    close: list[float]
    volume: list[float]


class BatchKlineResponse(BaseModel):
    # Only codes the backend could serve are present (caller treats absent codes
    # as unseeded), mirroring the per-code omission of ``batch_klines``.
    klines: list[RawKline]


def _raw_kline_entry(code: str, df: pd.DataFrame | None) -> RawKline | None:
    """Serialise one OHLCV frame to the neutral raw-array shape, or ``None``.

    Mirrors ``to_payload``'s date/volume handling (drop non-plottable bars,
    intraday-aware date format, volume NaN -> 0) without computing indicators.
    """
    if df is None or getattr(df, "empty", True):
        return None
    data = df.dropna(subset=["open", "high", "low", "close"])
    data = data[~data.index.duplicated(keep="last")].sort_index()
    if data.empty:
        return None
    idx = pd.DatetimeIndex(pd.to_datetime(data.index))
    has_intraday = bool(
        (idx.hour != 0).any() or (idx.minute != 0).any() or (idx.second != 0).any()
    )
    date_fmt = "%Y-%m-%d %H:%M:%S" if has_intraday else "%Y-%m-%d"
    return RawKline(
        code=code,
        dates=idx.strftime(date_fmt).tolist(),
        open=[float(x) for x in data["open"]],
        high=[float(x) for x in data["high"]],
        low=[float(x) for x in data["low"]],
        close=[float(x) for x in data["close"]],
        volume=[float(x) for x in data["volume"].fillna(0.0)],
    )


@router.post("/klines", response_model=BatchKlineResponse)
async def post_klines(body: BatchKlineRequest) -> BatchKlineResponse:
    """Raw OHLCV for many symbols in one request (no indicators).

    The lean counterpart to ``/kline/payloads``: the TUI momentum scanner (and
    its cloud ``remote`` backend) seed rolling buffers from this, so it returns
    only the OHLCV arrays ``remote_backend.get_kline`` already parses, skipping
    the indicator computation/serialisation the image wall needs. Codes are
    grouped by market and each group is fetched in one batched call so a backend
    with a native batch (tickflow) collapses the group into one round-trip;
    codes the backend can't serve are simply omitted from the response.
    """
    # Validate markets up front so a bad value is a clean 422 (not a null cell).
    for market in {s.market for s in body.symbols if s.market}:
        if market not in _VALID_MARKETS and market not in _SECTOR_DOMAINS:
            raise HTTPException(status_code=422, detail=f"unsupported market '{market}'")

    # Group codes by market so each domain is fetched in a single batched call.
    groups: dict[str | None, list[str]] = {}
    for sym in body.symbols:
        groups.setdefault(sym.market, []).append(sym.code)

    def fetch_group(market: str | None, codes: list[str]) -> dict[str, RawKline]:
        try:
            batch = _load_ohlc_batch_cached(codes, body.interval, body.start, market)
        except Exception:
            logger.debug(
                "market.klines.fetch_failed", market=market, codes=codes, exc_info=True
            )
            return {}
        out: dict[str, RawKline] = {}
        for code, df in batch.items():
            try:
                entry = _raw_kline_entry(code, df)
            except Exception:
                logger.debug("market.klines.build_failed", code=code, exc_info=True)
                continue
            if entry is not None:
                out[code] = entry
        return out

    t0 = time.perf_counter()
    fetched: dict[str, RawKline] = {}
    for part in await asyncio.gather(
        *(asyncio.to_thread(fetch_group, m, c) for m, c in groups.items())
    ):
        fetched.update(part)
    fetch_ms = (time.perf_counter() - t0) * 1000

    # Preserve request order; omit codes the backend couldn't serve.
    klines = [fetched[s.code] for s in body.symbols if s.code in fetched]
    logger.info(
        "market.klines",
        symbols=len(body.symbols),
        groups=len(groups),
        served=len(klines),
        fetch_ms=round(fetch_ms),
    )
    return BatchKlineResponse(klines=klines)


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
    if market and market not in _VALID_MARKETS:
        raise HTTPException(status_code=422, detail=f"unsupported market '{market}'")
    if market and market.startswith("cn_future"):
        source = "nanhua"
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

    # Prefer core-data's batch path: newer versions route by domain and use
    # backend batch capabilities when available.
    try:
        batch = await asyncio.to_thread(fetch_quote, symbols, market=market, source=source)
    except Exception:
        logger.debug("market.quote.batch_failed", symbols=symbols, exc_info=True)
        batch = None

    if isinstance(batch, pd.DataFrame) and not batch.empty:
        for symbol in symbols:
            if symbol not in batch.index:
                continue
            row = batch.loc[symbol]
            # Defensive: duplicated index can return a DataFrame; keep first row.
            if isinstance(row, pd.DataFrame):
                if row.empty:
                    continue
                row = row.iloc[0]
            snap = _series_to_snapshot(symbol, row)
            if snap.price is not None:
                quotes[symbol] = snap
    else:
        # Fallback for older/partial core-data behavior.
        def fetch_one(symbol: str) -> QuoteSnapshot | None:
            try:
                series = fetch_quote(symbol, market=market, source=source)
            except Exception:
                logger.debug("market.quote.fetch_failed", symbol=symbol, exc_info=True)
                return None
            snap = _series_to_snapshot(symbol, series)
            if snap.price is None:
                return None
            return snap

        results = await asyncio.gather(
            *(asyncio.to_thread(fetch_one, s) for s in symbols)
        )
        quotes = {s: snap for s, snap in zip(symbols, results) if snap is not None}

    logger.info("market.quote", requested=len(symbols), returned=len(quotes))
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

