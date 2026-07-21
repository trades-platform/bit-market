"""Indicator tool: latest value of a single indicator per instrument.

Namespace: ``indicator``. Supports ``ma_angle``, ``sma`` and Bollinger ``bb``
(%B), all computed through the shared core-ti engine with column names resolved
from the engine (never hardcoded).
"""

from __future__ import annotations

from typing import Any

import pandas as pd
from core_ti.schema import resolve_output_names

from app.services.ai_insight.tools.base import (
    _CODES_PARAM,
    _FREQ_PARAM,
    ToolContext,
    ToolError,
    ToolSpec,
    _resolve_codes,
    _resolve_freq,
    register,
)
from app.services.indicators import get_engine, indicator_column

#: Indicators exposed by ``compute_indicator``.
_SUPPORTED_INDICATORS = ("ma_angle", "sma", "bb")
_DEFAULT_BB_STD = 2.0


def _bb_percent_b(frame: pd.DataFrame, period: int, std: float) -> float | None:
    """Latest Bollinger %B = (close - lower) / (upper - lower), engine-backed."""
    engine = get_engine()
    engine.bb(frame, period=period, std=std)
    upper_col, _mid_col, lower_col = resolve_output_names(
        engine.get_indicator("bb").outputs,
        {"period": period, "std": std},
    )
    upper = frame[upper_col].iloc[-1]
    lower = frame[lower_col].iloc[-1]
    if pd.isna(upper) or pd.isna(lower):
        return None
    width = float(upper) - float(lower)
    if width == 0:
        return None
    close = float(frame["close"].iloc[-1])
    return (close - float(lower)) / width


async def _compute_indicator(
    ctx: ToolContext,
    codes: Any,
    indicator: Any = None,
    period: Any = None,
    freq: Any = None,
    std: Any = None,
    **_: Any,
) -> dict[str, Any]:
    wanted = _resolve_codes(ctx, codes)
    if indicator not in _SUPPORTED_INDICATORS:
        raise ToolError(
            f"unsupported indicator '{indicator}'; allowed: "
            f"{', '.join(_SUPPORTED_INDICATORS)}"
        )
    try:
        period_i = int(period)
    except (TypeError, ValueError):
        raise ToolError("`period` must be an integer")
    if period_i < 1 or period_i > 500:
        raise ToolError("`period` must be between 1 and 500")
    resolved_freq = _resolve_freq(freq)

    std_f = _DEFAULT_BB_STD
    if indicator == "bb" and std not in (None, ""):
        try:
            std_f = float(std)
        except (TypeError, ValueError):
            raise ToolError("`std` must be a number")
        if std_f <= 0 or std_f > 5:
            raise ToolError("`std` must be between 0 and 5")

    data = await ctx.cache.get(wanted, resolved_freq)

    results: dict[str, Any] = {}
    for code in wanted:
        df = data.get(code)
        if df is None:
            results[code] = {"error": "no data available"}
            continue
        if len(df) < period_i + 2:
            results[code] = {"error": "insufficient data"}
            continue
        frame = df.copy()
        engine = get_engine()
        if indicator == "ma_angle":
            engine.sma(frame, period=period_i)
            engine.ma_angle(frame, ma_period=period_i)
            col = indicator_column("ma_angle", ma_period=period_i)
            value: Any = frame[col].iloc[-1]
        elif indicator == "bb":
            value = _bb_percent_b(frame, period_i, std_f)
        else:  # sma
            engine.sma(frame, period=period_i)
            col = indicator_column("sma", period=period_i)
            value = frame[col].iloc[-1]
        if value is None or pd.isna(value):
            results[code] = {"error": "insufficient data"}
            continue
        entry = {
            "indicator": indicator,
            "period": period_i,
            "freq": resolved_freq,
            "value": round(float(value), 4),
            "close": round(float(frame["close"].iloc[-1]), 4),
        }
        if indicator == "bb":
            entry["std"] = std_f
        results[code] = entry
    return results


register(
    ToolSpec(
        name="compute_indicator",
        description=(
            "indicator: latest value of a single indicator for each instrument. "
            "Supports 'ma_angle' (MA slope in degrees), 'sma', and 'bb' (Bollinger "
            "%B: ~1 hugs the upper band, ~0 the lower). Honors the requested period "
            "(e.g. 60 for MA60), freq, and for 'bb' an optional std multiplier."
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": _CODES_PARAM,
                "indicator": {
                    "type": "string",
                    "enum": list(_SUPPORTED_INDICATORS),
                    "description": "Indicator name.",
                },
                "period": {
                    "type": "integer",
                    "description": "Lookback period, e.g. 20 or 60.",
                },
                "freq": _FREQ_PARAM,
                "std": {
                    "type": "number",
                    "description": "Std-dev multiplier for 'bb' (default 2.0); ignored otherwise.",
                },
            },
            "required": ["codes", "indicator", "period"],
        },
        executor=_compute_indicator,
    )
)
