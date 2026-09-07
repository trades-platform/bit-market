"""Static K-line image rendering via mplfinance.

Runs headless (Agg backend) and reuses core-ti-computed indicator columns so the
PNG matches the interactive chart exactly (Decision 6).
"""

from __future__ import annotations

import io

import matplotlib

matplotlib.use("Agg")  # headless, must precede pyplot/mplfinance import

import matplotlib.pyplot as plt  # noqa: E402
import mplfinance as mpf  # noqa: E402

from app.services.kline.contract import validate_ohlcv  # noqa: E402
from app.services.kline.indicators import compute_indicators  # noqa: E402
from app.services.kline.models import IndicatorConfig  # noqa: E402
from app.services.kline.trendline import DOWN_COLOR as _TREND_DOWN  # noqa: E402
from app.services.kline.trendline import UP_COLOR as _TREND_UP  # noqa: E402
from app.services.kline.trendline import compute_trendlines  # noqa: E402

# mplfinance expects capitalized OHLCV column names.
_OHLCV_RENAME = {
    "open": "Open",
    "high": "High",
    "low": "Low",
    "close": "Close",
    "volume": "Volume",
}

# A股惯例：红涨绿跌。颜色与前端交互式图表 (lightweightRenderer) 保持一致。
_UP_COLOR = "#ef5350"  # 涨
_DOWN_COLOR = "#26a69a"  # 跌
_CN_MARKET_COLORS = mpf.make_marketcolors(
    up=_UP_COLOR,
    down=_DOWN_COLOR,
    edge={"up": _UP_COLOR, "down": _DOWN_COLOR},
    wick={"up": _UP_COLOR, "down": _DOWN_COLOR},
    volume={"up": _UP_COLOR, "down": _DOWN_COLOR},
)
_CN_STYLE = mpf.make_mpf_style(base_mpf_style="yahoo", marketcolors=_CN_MARKET_COLORS)


def render_image(
    df,
    config: IndicatorConfig | None = None,
    *,
    title: str | None = None,
    style=None,
    interval: str = "1d",
) -> bytes:
    """Render *df* as a candlestick PNG and return the image bytes.

    ``interval`` parameterizes interval-aware extras (trendline detection
    spacing); it defaults to the daily chart like the image endpoint.
    """
    config = config or IndicatorConfig()
    data = validate_ohlcv(df)
    data, indicator_map, _ = compute_indicators(data, config)

    plot_df = data.rename(columns=_OHLCV_RENAME)

    addplots = []
    # Main-panel overlays from core-ti columns (not mplfinance's mav) for consistency.
    for ma in config.ma:
        col = f"sma_{ma.period}"
        if ma.enabled and col in data.columns:
            addplots.append(mpf.make_addplot(data[col], color=ma.color, width=ma.width))

    if config.boll.enabled:
        for name in indicator_map.get("boll", []):
            if name in data.columns:
                addplots.append(mpf.make_addplot(data[name], color=config.boll.color, width=config.boll.width))

    # Trendline: color by direction (the canonical red-up/green-down
    # pair), everything else fixed (solid, bold); a break shows solely as
    # the series stopping at its break bar (NaN outside the span renders
    # as a gap, like BOLL warm-up).
    if config.trend.enabled:
        data, trend_meta = compute_trendlines(data, interval)
        meta = trend_meta.get("trend_1")
        if meta is not None:
            color = _TREND_UP if meta.dir == "up" else _TREND_DOWN
            addplots.append(mpf.make_addplot(data["trend_1"], color=color, width=2.0))

    # MACD occupies its own panel below the (optional) volume panel.
    macd_panel = (2 if config.volume else 1) if config.macd.enabled else None
    if config.macd.enabled and "macd" in indicator_map:
        line, signal, hist = indicator_map["macd"]
        if all(c in data.columns for c in (line, signal, hist)):
            addplots.append(mpf.make_addplot(data[line], panel=macd_panel, color="#2962FF", width=1.0))
            addplots.append(mpf.make_addplot(data[signal], panel=macd_panel, color="#FF6D00", width=1.0))
            addplots.append(mpf.make_addplot(data[hist], panel=macd_panel, type="bar", color="#9598A1"))

    # Give the price panel the lion's share of the vertical space; sub-panels
    # (volume / MACD) only need a sliver. Panels are stacked main → volume → macd.
    panel_ratios = [6.0]
    if config.volume:
        panel_ratios.append(1.5)
    if config.macd.enabled:
        panel_ratios.append(1.8)

    kwargs: dict = {
        "type": "candle",
        "style": style or _CN_STYLE,
        "volume": config.volume,
        "figsize": (12, 8),
        "returnfig": True,
        "tight_layout": True,
        "scale_padding": {"left": 0.4, "right": 0.6, "top": 0.7, "bottom": 0.5},
    }
    if len(panel_ratios) > 1:
        kwargs["panel_ratios"] = tuple(panel_ratios)
    if addplots:
        kwargs["addplot"] = addplots
    if title:
        kwargs["title"] = title

    fig, _axes = mpf.plot(plot_df, **kwargs)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=120, bbox_inches="tight", pad_inches=0.05)
    plt.close(fig)
    return buf.getvalue()
