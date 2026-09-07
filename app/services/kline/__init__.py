"""K-line charting services.

Engine-neutral data, indicator computation (via core-ti), static image
rendering (mplfinance) and range analysis. The input to every function is a
pandas ``DataFrame`` with a ``DatetimeIndex`` and at least the lowercase
columns ``open, high, low, close, volume``. Sourcing that data is out of scope.
"""

from app.services.kline.analysis import analyze_range
from app.services.kline.contract import normalize_columns, validate_ohlcv
from app.services.kline.image import render_image
from app.services.kline.indicators import compute_indicators
from app.services.kline.models import (
    BollConfig,
    ChartPayload,
    IndicatorConfig,
    MaConfig,
    MacdConfig,
    RangeStats,
    TrendConfig,
)
from app.services.kline.payload import to_payload

__all__ = [
    "analyze_range",
    "normalize_columns",
    "validate_ohlcv",
    "render_image",
    "compute_indicators",
    "to_payload",
    "BollConfig",
    "ChartPayload",
    "IndicatorConfig",
    "MaConfig",
    "MacdConfig",
    "RangeStats",
    "TrendConfig",
]
