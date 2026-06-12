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

# mplfinance expects capitalized OHLCV column names.
_OHLCV_RENAME = {
    "open": "Open",
    "high": "High",
    "low": "Low",
    "close": "Close",
    "volume": "Volume",
}


def render_image(
    df,
    config: IndicatorConfig | None = None,
    *,
    title: str | None = None,
    style: str = "yahoo",
) -> bytes:
    """Render *df* as a candlestick PNG and return the image bytes."""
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

    # MACD occupies its own panel below the (optional) volume panel.
    macd_panel = (2 if config.volume else 1) if config.macd.enabled else None
    if config.macd.enabled and "macd" in indicator_map:
        line, signal, hist = indicator_map["macd"]
        if all(c in data.columns for c in (line, signal, hist)):
            addplots.append(mpf.make_addplot(data[line], panel=macd_panel, color="#2962FF", width=1.0))
            addplots.append(mpf.make_addplot(data[signal], panel=macd_panel, color="#FF6D00", width=1.0))
            addplots.append(mpf.make_addplot(data[hist], panel=macd_panel, type="bar", color="#9598A1"))

    kwargs: dict = {
        "type": "candle",
        "style": style,
        "volume": config.volume,
        "figsize": (12, 8),
        "returnfig": True,
    }
    if addplots:
        kwargs["addplot"] = addplots
    if title:
        kwargs["title"] = title

    fig, _axes = mpf.plot(plot_df, **kwargs)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=120, bbox_inches="tight")
    plt.close(fig)
    return buf.getvalue()
