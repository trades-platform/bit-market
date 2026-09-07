"""Build the engine-neutral :class:`ChartPayload` from a DataFrame."""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.services.kline.contract import validate_ohlcv
from app.services.kline.indicators import compute_indicators
from app.services.kline.models import ChartPayload, IndicatorConfig, IndicatorStyle

#: Decimal places kept for emitted price-scale series (OHLC + indicators). Four
#: is well beyond any tracked market's real tick precision (A-share/HK/US ~2-3dp,
#: futures ~0-2dp) and just trims the long float-arithmetic tails off the JSON
#: payload; it also keeps small oscillators (e.g. %B, bandwidth) readable.
_PRICE_DECIMALS = 4


def _floats(series: pd.Series, ndigits: int | None = None) -> list[float]:
    # Vectorised: numpy's ``tolist`` builds the Python list in C, far cheaper
    # than a per-element ``float(v)`` loop over thousands of bars. ``ndigits``
    # rounds in C too (used to trim float noise off price columns).
    arr = series.to_numpy(dtype="float64")
    if ndigits is not None:
        arr = np.round(arr, ndigits)
    return arr.tolist()


def _floats_nullable(series: pd.Series, ndigits: int | None = None) -> list[float | None]:
    # Vectorised NaN -> None: convert to an object array and null the NaN slots
    # in one masked assignment, then ``tolist`` in C. Avoids a Python-level
    # ``math.isnan`` check per element (indicator series are NaN-heavy at the
    # warm-up edge). ``ndigits`` rounds the finite values in C first.
    arr = series.to_numpy(dtype="float64")
    if ndigits is not None:
        arr = np.round(arr, ndigits)
    obj = arr.astype(object)
    obj[np.isnan(arr)] = None
    return obj.tolist()


def to_payload(
    symbol: str, df: pd.DataFrame, config: IndicatorConfig | None = None
) -> ChartPayload:
    """Convert *df* into an engine-neutral chart payload for *symbol*.

    The OHLCV arrays are emitted in neutral form (each as its own array); the
    renderer reshapes them for its charting library. Indicator series are keyed
    by their resolved core-ti column name, with ``indicator_map`` linking config
    keys to those names so the frontend never hardcodes them.
    """
    config = config or IndicatorConfig()
    # core_data records the serving backend on every kline DataFrame as
    # ``df.attrs["source"]``; capture it from the *original* frame before any
    # transformation, since the validate/scrub steps below drop ``attrs``.
    source = df.attrs.get("source")
    data = validate_ohlcv(df)
    # Upstream feeds (notably nanhua intraday futures) occasionally emit a bar
    # with a duplicate timestamp. The chart renderer requires strictly
    # increasing, unique times; a repeated time makes lightweight-charts'
    # ``setData`` reject the series and hang the page. Collapse duplicates
    # (keep the last) and keep the index ordered so every consumer sees a clean,
    # strictly-increasing time axis.
    data = data[~data.index.duplicated(keep="last")].sort_index()
    # A bar with a missing OHLC value (common in futures: rolled/halted/gap
    # sessions) is not a displayable candle. Left in place its NaN serializes to
    # JSON ``null`` and feeds a null candle into the chart renderers, where the
    # price-axis auto-scale degenerates and hangs the page. Drop such bars at the
    # source so every consumer (the chart renderer + the static image) sees only
    # plottable candles.
    data = data.dropna(subset=["open", "high", "low", "close"])
    data, indicator_map, sub_panels = compute_indicators(data, config)

    indicators: dict[str, list[float | None]] = {}
    for names in indicator_map.values():
        for name in names:
            if name in data.columns:
                indicators[name] = _floats_nullable(data[name], _PRICE_DECIMALS)

    # Build indicator styles from config so renderers know colors/widths.
    indicator_styles: dict[str, IndicatorStyle] = {}
    for ma in config.ma:
        key = f"ma_{ma.period}"
        indicator_styles[key] = IndicatorStyle(color=ma.color, width=ma.width)
    if config.boll.enabled:
        indicator_styles["boll"] = IndicatorStyle(
            color=config.boll.color, width=config.boll.width, lineStyle="dashed"
        )

    # Intraday bars carry a time-of-day component; emit it so each bar has a
    # unique, strictly-increasing timestamp. Daily+ bars stay date-only.
    idx = data.index
    has_intraday = bool(
        (idx.hour != 0).any() or (idx.minute != 0).any() or (idx.second != 0).any()
    )
    date_fmt = "%Y-%m-%d %H:%M:%S" if has_intraday else "%Y-%m-%d"

    return ChartPayload(
        symbol=symbol,
        source=source,
        dates=idx.strftime(date_fmt).tolist(),
        open=_floats(data["open"], _PRICE_DECIMALS),
        high=_floats(data["high"], _PRICE_DECIMALS),
        low=_floats(data["low"], _PRICE_DECIMALS),
        close=_floats(data["close"], _PRICE_DECIMALS),
        # OHLC is NaN-free after the dropna above; volume may still be missing on
        # an otherwise-valid bar, so coerce it to 0 rather than leak a JSON null.
        volume=_floats(data["volume"].fillna(0.0)),
        indicators=indicators,
        indicator_map=indicator_map,
        indicator_styles=indicator_styles,
        sub_panels=sub_panels,
    )
