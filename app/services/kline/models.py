"""Engine-neutral models for K-line charting.

These models are the contract shared between the backend, the frontend's
Lightweight Charts renderer and the static-image renderer. They are
deliberately free of any single rendering library's data shape.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class MaConfig(BaseModel):
    """A single moving-average line."""

    period: int = Field(default=20, ge=1, le=1000)
    color: str = "#2962FF"
    width: float = Field(default=1.0, gt=0, le=10)
    enabled: bool = True


class BollConfig(BaseModel):
    """Bollinger Bands overlay."""

    enabled: bool = False
    period: int = Field(default=20, ge=2, le=1000)
    std: float = Field(default=2.0, gt=0, le=10)
    color: str = "#FF6D00"
    width: float = Field(default=1.0, gt=0, le=10)


class MacdConfig(BaseModel):
    """MACD sub-panel."""

    enabled: bool = False
    fast: int = Field(default=12, ge=1, le=1000)
    slow: int = Field(default=26, ge=1, le=1000)
    signal: int = Field(default=9, ge=1, le=1000)


class RsConfig(BaseModel):
    """Weinstein relative-strength sub-panel (stock vs benchmark indices).

    ``benchmarks`` empty means default resolution: the stock's persisted
    default benchmark (materialized on first use). ``window`` is in bars of
    the chart's interval; ``0`` (the default) picks the norm family's window
    automatically — 260 daily / 52 weekly / 12 monthly bars (the book's
    52-week norm), the interval-matched trading-day ladder on intraday
    (equity session density, or the charted variety's own session density
    for futures). Values are computed on demand per request — nothing
    about RS is persisted except the mapping.
    """

    enabled: bool = False
    benchmarks: list[str] = Field(default_factory=list)
    window: int = Field(default=0, ge=0, le=1000)


class TrendConfig(BaseModel):
    """Automatic trendline overlay (Weinstein-style, 《笑傲牛熊》).

    Detection parameters are system-fixed per interval (see ``trendline.py``
    and the add-trendlines design); the config only toggles the feature.
    """

    enabled: bool = False


class IndicatorConfig(BaseModel):
    """Engine-neutral indicator configuration consumed by every renderer."""

    ma: list[MaConfig] = Field(default_factory=list)
    boll: BollConfig = Field(default_factory=BollConfig)
    macd: MacdConfig = Field(default_factory=MacdConfig)
    rs: RsConfig = Field(default_factory=RsConfig)
    trend: TrendConfig = Field(default_factory=TrendConfig)
    volume: bool = True


class IndicatorStyle(BaseModel):
    """Visual style for an indicator series."""

    color: str = "#2962FF"
    width: float = 1.0
    # camelCase to mirror the frontend ``IndicatorStyle`` contract; the
    # payload's snake_case keys stay untouched elsewhere.
    lineStyle: Literal["solid", "dashed"] = "solid"


class TrendLineMeta(BaseModel):
    """Direction and state of one detected trendline (trend_1 = newest)."""

    dir: Literal["up", "down"]
    broken: bool


class ChartPayload(BaseModel):
    """Engine-neutral OHLCV + indicator payload for a symbol."""

    symbol: str
    # Backend that actually served this data, as recorded by core_data on the
    # fetched DataFrame (``df.attrs["source"]`` — the post-fallback winner, e.g.
    # "nanhua"/"tdx"/"tencent"/"baidu"). ``None`` when the producer set none.
    source: str | None = None
    dates: list[str]
    open: list[float]
    high: list[float]
    low: list[float]
    close: list[float]
    volume: list[float]
    # Computed indicator series keyed by resolved column name (e.g. "sma_5").
    indicators: dict[str, list[float | None]] = Field(default_factory=dict)
    # Maps a config key (e.g. "ma_5", "boll", "macd") to its resolved series names.
    indicator_map: dict[str, list[str]] = Field(default_factory=dict)
    # Visual styles per indicator key (e.g. "ma_20" -> {color, width}).
    indicator_styles: dict[str, IndicatorStyle] = Field(default_factory=dict)
    # Active sub-panels below the price panel, in display order (e.g. ["volume", "macd"]).
    sub_panels: list[str] = Field(default_factory=list)
    # Display names for RS series (column key "rs_000300" -> "沪深300"), so the
    # renderers' legends identify the benchmark without a catalogue lookup.
    rs_benchmark_names: dict[str, str] = Field(default_factory=dict)
    # Detected-trendline metadata (key "trend_1" -> direction and broken
    # state), riding the payload alongside the line's per-bar series.
    trend_meta: dict[str, TrendLineMeta] = Field(default_factory=dict)


class RangeStats(BaseModel):
    """Interval statistics for a selected time range."""

    start: str | None = None
    end: str | None = None
    count: int = 0
    change_percent: float = 0.0
    amplitude_percent: float = 0.0
    average_price: float = 0.0
    total_volume: float = 0.0
    high: float = 0.0
    low: float = 0.0
