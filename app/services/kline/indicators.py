"""Technical-indicator computation via the ``core-ti`` library.

core-ti is the single source of truth for indicator math so the interactive
chart and the static image never disagree. We use the pure-Python ``pandas``
backend (Decision 7). Volume is raw data and is intentionally not computed here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pandas as pd
from core_ti import IndicatorEngine

if TYPE_CHECKING:
    from app.services.kline.models import IndicatorConfig

# core-ti's engine operates on the passed DataFrame; a single shared instance
# with the pandas backend is safe to reuse across requests.
_engine = IndicatorEngine(backend="pandas")


def compute_indicators(
    df: pd.DataFrame, config: "IndicatorConfig"
) -> tuple[pd.DataFrame, dict[str, list[str]], list[str]]:
    """Compute the indicators requested by *config* onto a copy of *df*.

    Returns
    -------
    (df, indicator_map, sub_panels)
        ``df`` with added indicator columns; ``indicator_map`` mapping a stable
        config key (e.g. ``"ma_5"``, ``"boll"``, ``"macd"``) to its resolved
        core-ti column names; ``sub_panels`` listing active panels below the
        price panel in display order.
    """
    from app.services.kline.models import IndicatorConfig  # noqa: F401

    out = df.copy()
    indicator_map: dict[str, list[str]] = {}
    sub_panels: list[str] = []

    pipe = _engine.pipe(out)
    has_work = False

    for ma in config.ma:
        if not ma.enabled:
            continue
        pipe = pipe.sma(period=ma.period)
        indicator_map[f"ma_{ma.period}"] = [f"sma_{ma.period}"]
        has_work = True

    if config.boll.enabled:
        p = config.boll.period
        pipe = pipe.bb(period=p, std=config.boll.std)
        indicator_map["boll"] = [f"bb_{p}_upper", f"bb_{p}_mid", f"bb_{p}_lower"]
        has_work = True

    if config.macd.enabled:
        f, s, sig = config.macd.fast, config.macd.slow, config.macd.signal
        pipe = pipe.macd(fast=f, slow=s, signal=sig)
        indicator_map["macd"] = [
            f"macd_{f}_{s}_line",
            f"macd_{f}_{s}_signal",
            f"macd_{f}_{s}_hist",
        ]
        has_work = True

    if has_work:
        out = pipe.result()

    if config.volume:
        sub_panels.append("volume")
    if config.macd.enabled:
        sub_panels.append("macd")

    return out, indicator_map, sub_panels
