from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from core_data import batch_klines as fetch_klines_batch
from core_data import get_kline as fetch_kline

from app.services.kline import (
    ChartPayload,
    IndicatorConfig,
    RangeStats,
    analyze_range,
    render_image,
    to_payload,
)

import asyncio
import time

import structlog

router = APIRouter(prefix="/market", tags=["market"])

logger = structlog.get_logger(__name__)

# Market domains core-data is configured to route (see ``configure_market_data``
# in ``app.main``). A caller-supplied ``market`` must be one of these.
_VALID_MARKETS = frozenset(
    {
        "cn_stock",
        "cn_index",
        "cn_fund",
        "cn_etf",
        "cn_future",
        "cn_future_index",
        "cn_future_continuous",
        "cn_future_main",
    }
)

def _load_ohlc(symbol: str, interval: str = "1d", start: str = "-1y", market: str | None = None):
    """Fetch real OHLCV data for a symbol via core-data.

    When ``market`` is supplied by the caller (e.g. the futures view sends a
    ``cn_future_*`` domain) it is validated against the known routing domains and
    forwarded to core-data so the request hits the right backend; futures domains
    additionally route through nanhua. Without a ``market`` the default core-data
    routing is used.
    """
    if market:
        if market not in _VALID_MARKETS:
            raise HTTPException(status_code=422, detail=f"unsupported market '{market}'")
        source = "nanhua" if market.startswith("cn_future") else None
        return fetch_kline(symbol, interval, market=market, start=start, source=source)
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
    if market:
        source = "nanhua" if market.startswith("cn_future") else None
        return fetch_klines_batch(codes, interval, market=market, start=start, source=source)
    return fetch_klines_batch(codes, interval, start=start)


@router.get("/kline/{symbol}", response_model=ChartPayload)
async def get_kline(
    symbol: str, interval: str = "1d", start: str = "-1y", market: str | None = None
) -> ChartPayload:
    """Engine-neutral K-line payload with default indicators (volume on)."""
    return to_payload(symbol, _load_ohlc(symbol, interval, start, market), IndicatorConfig())


@router.post("/kline/{symbol}/payload", response_model=ChartPayload)
async def post_kline_payload(
    symbol: str,
    config: IndicatorConfig,
    interval: str = "1d",
    start: str = "-1y",
    market: str | None = None,
) -> ChartPayload:
    """K-line payload computed for a caller-supplied indicator configuration."""
    return to_payload(symbol, _load_ohlc(symbol, interval, start, market), config)


@router.post("/kline/{symbol}/indicators")
async def post_kline_indicators(
    symbol: str,
    config: IndicatorConfig,
    interval: str = "1d",
    start: str = "-1y",
    market: str | None = None,
) -> dict:
    """Indicator series only (no OHLC) for fast parameter updates."""
    payload = to_payload(symbol, _load_ohlc(symbol, interval, start, market), config)
    return {
        "indicators": payload.indicators,
        "indicator_map": payload.indicator_map,
        "indicator_styles": {k: v.model_dump() for k, v in payload.indicator_styles.items()},
        "sub_panels": payload.sub_panels,
    }


@router.get("/kline/{symbol}/image")
async def get_kline_image(symbol: str, volume: bool = True, market: str | None = None) -> Response:
    """Static PNG of the candlestick chart."""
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
        if market not in _VALID_MARKETS:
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


class RangeRequest(BaseModel):
    """Inclusive datetime bounds for an interval-statistics query."""

    start: str | None = None
    end: str | None = None


@router.post("/kline/{symbol}/analysis", response_model=RangeStats)
async def post_kline_analysis(
    symbol: str, body: RangeRequest, market: str | None = None
) -> RangeStats:
    """Interval statistics for the ``[start, end]`` slice of a symbol's series."""
    return analyze_range(_load_ohlc(symbol, market=market), body.start, body.end)
