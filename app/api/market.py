from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from core_data import get_kline as fetch_kline

from app.services.kline import (
    ChartPayload,
    IndicatorConfig,
    RangeStats,
    analyze_range,
    render_image,
    to_payload,
)

router = APIRouter(prefix="/market", tags=["market"])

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

MOCK_INDICES = [
    {"name": "上证综指", "value": 3356.72, "change": 12.35, "change_percent": 0.37},
    {"name": "恒生指数", "value": 19845.33, "change": -89.21, "change_percent": -0.45},
    {"name": "标普500", "value": 5892.15, "change": 24.67, "change_percent": 0.42},
    {"name": "沪深300", "value": 3912.48, "change": 8.76, "change_percent": 0.22},
]

MOCK_QUOTES = [
    {"symbol": "600519", "name": "贵州茅台", "price": 1756.0, "change": 56.0, "change_percent": 3.3},
    {"symbol": "300750", "name": "宁德时代", "price": 234.5, "change": 12.8, "change_percent": 5.77},
    {"symbol": "601318", "name": "中国平安", "price": 52.3, "change": 2.1, "change_percent": 4.18},
    {"symbol": "000858", "name": "五粮液", "price": 156.8, "change": 5.2, "change_percent": 3.43},
    {"symbol": "002594", "name": "比亚迪", "price": 312.0, "change": 14.0, "change_percent": 4.7},
]


@router.get("/indices")
async def get_indices():
    return MOCK_INDICES


@router.get("/quotes")
async def get_quotes():
    return MOCK_QUOTES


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


@router.post("/kline/{symbol}/image")
async def post_kline_image(
    symbol: str,
    config: IndicatorConfig,
    interval: str = "1d",
    start: str = "-1y",
    market: str | None = None,
) -> Response:
    """Static PNG rendered with a caller-supplied indicator configuration.

    Mirrors the interactive ``/payload`` endpoint so a batch image wall can reuse
    the same persisted indicator settings (MA/BOLL/MACD) and stay visually
    consistent with the full interactive chart.
    """
    png = render_image(_load_ohlc(symbol, interval, start, market), config, title=symbol)
    return Response(content=png, media_type="image/png")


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
