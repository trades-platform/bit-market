"""Read-only, owner-scoped analysis tools for the agentic AI insight loop.

Tools are declared once in a protocol-agnostic registry (name, description,
JSON-Schema parameters, async executor). The LLM client renders them into each
provider protocol's format; the agent loop executes them. Every tool:

- accepts a list of ``codes`` and returns results keyed by code,
- treats the caller's own instruments as the named scope, but MAY analyze any
  market code the user explicitly provides (bounded by a per-call cap),
- is strictly read-only,
- returns a per-code error entry for codes with no available data instead of
  failing the whole call, and raises :class:`ToolError` only for invalid arguments.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import pandas as pd
from core_data import Frequency

from app.services.ai_insight.cache import MarketDataCache
from app.services.analysis.scoring import blend, classify, ma_angles
from app.services.indicators import get_engine, indicator_column

#: Frequencies tools accept (mirrors the market-data provider).
SUPPORTED_FREQUENCIES: tuple[str, ...] = tuple(f.value for f in Frequency)
_DEFAULT_FREQUENCY = Frequency.DAILY.value
_INTRADAY_FREQUENCY = Frequency.HOUR_2.value

#: Indicators exposed by ``compute_indicator``.
_SUPPORTED_INDICATORS = ("ma_angle", "sma")

#: Bounds for the kline tail length.
_MIN_KLINE_BARS = 1
_MAX_KLINE_BARS = 200
_DEFAULT_KLINE_BARS = 30

#: Upper bound on codes per tool call (guards against runaway model requests;
#: non-owned codes are still reported per-code rather than aborting the call).
_MAX_CODES_PER_CALL = 50


class ToolError(Exception):
    """Raised by an executor for invalid arguments (reported back to the model)."""


@dataclass
class ToolContext:
    """Per-request state shared by every tool invocation."""

    #: code -> name for the caller's instruments in scope for this request.
    owned: dict[str, str]
    cache: MarketDataCache


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    executor: Callable[..., Awaitable[dict[str, Any]]]


def _resolve_codes(ctx: ToolContext, codes: Any) -> list[str]:
    if not isinstance(codes, list) or not codes:
        raise ToolError("`codes` must be a non-empty list of instrument codes")
    resolved = [str(c) for c in codes]
    if len(resolved) > _MAX_CODES_PER_CALL:
        raise ToolError("too many codes requested for this analysis")
    return resolved


def _resolve_freq(freq: Any) -> str:
    if freq in (None, ""):
        return _DEFAULT_FREQUENCY
    if freq not in SUPPORTED_FREQUENCIES:
        raise ToolError(
            f"unsupported freq '{freq}'; allowed: {', '.join(SUPPORTED_FREQUENCIES)}"
        )
    return str(freq)


async def _get_quant_score(ctx: ToolContext, codes: Any, **_: Any) -> dict[str, Any]:
    wanted = _resolve_codes(ctx, codes)
    intraday = await ctx.cache.get(wanted, _INTRADAY_FREQUENCY)
    daily = await ctx.cache.get(wanted, _DEFAULT_FREQUENCY)

    results: dict[str, Any] = {}
    for code in wanted:
        idf, ddf = intraday.get(code), daily.get(code)
        if idf is None and ddf is None:
            results[code] = {"error": "no data available"}
            continue
        ia = ma_angles(idf) if idf is not None else None
        da = ma_angles(ddf) if ddf is not None else None
        if ia is None or da is None:
            results[code] = {"error": "insufficient data"}
            continue
        short = blend(ia[0], da[0])
        long = blend(ia[1], da[1])
        results[code] = {
            "name": ctx.owned.get(code, code),
            "short_score": round(short, 4),
            "long_score": round(long, 4),
            "quadrant": classify(short, long),
            "snapshot": {
                "intraday": {"ma20": round(ia[0], 4), "ma60": round(ia[1], 4)},
                "daily": {"ma20": round(da[0], 4), "ma60": round(da[1], 4)},
            },
        }
    return results


async def _compute_indicator(
    ctx: ToolContext,
    codes: Any,
    indicator: Any = None,
    period: Any = None,
    freq: Any = None,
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
        else:  # sma
            engine.sma(frame, period=period_i)
            col = indicator_column("sma", period=period_i)
        value = frame[col].iloc[-1]
        if pd.isna(value):
            results[code] = {"error": "insufficient data"}
            continue
        results[code] = {
            "indicator": indicator,
            "period": period_i,
            "freq": resolved_freq,
            "value": round(float(value), 4),
            "close": round(float(frame["close"].iloc[-1]), 4),
        }
    return results


async def _get_klines(
    ctx: ToolContext, codes: Any, freq: Any = None, bars: Any = None, **_: Any
) -> dict[str, Any]:
    wanted = _resolve_codes(ctx, codes)
    resolved_freq = _resolve_freq(freq)
    if bars in (None, ""):
        n = _DEFAULT_KLINE_BARS
    else:
        try:
            n = int(bars)
        except (TypeError, ValueError):
            raise ToolError("`bars` must be an integer")
        n = max(_MIN_KLINE_BARS, min(_MAX_KLINE_BARS, n))

    data = await ctx.cache.get(wanted, resolved_freq)

    results: dict[str, Any] = {}
    for code in wanted:
        df = data.get(code)
        if df is None or df.empty:
            results[code] = {"error": "no data available"}
            continue
        tail = df.tail(n)
        recent = [
            {
                "t": str(idx)[:19],
                "o": round(float(row["open"]), 4),
                "h": round(float(row["high"]), 4),
                "l": round(float(row["low"]), 4),
                "c": round(float(row["close"]), 4),
                "v": round(float(row["volume"]), 2),
            }
            for idx, row in tail.iterrows()
        ]
        last = tail.iloc[-1]
        results[code] = {
            "freq": resolved_freq,
            "bars": len(tail),
            "latest_close": round(float(last["close"]), 4),
            "high": round(float(tail["high"].max()), 4),
            "low": round(float(tail["low"].min()), 4),
            "recent": recent,
        }
    return results


_CODES_PARAM = {
    "type": "array",
    "items": {"type": "string"},
    "description": (
        "Instrument codes to analyze. Prefer the caller's own instruments; you "
        "may also pass any market code the user explicitly names in the question."
    ),
}
_FREQ_PARAM = {
    "type": "string",
    "enum": list(SUPPORTED_FREQUENCIES),
    "description": "Bar frequency (default 1d).",
}


REGISTRY: dict[str, ToolSpec] = {
    "get_quant_score": ToolSpec(
        name="get_quant_score",
        description=(
            "Blended MA-angle quant score (short/long horizon), trend quadrant "
            "(1-4) and MA20/MA60 snapshot for each instrument. Use for an overall "
            "trend read."
        ),
        parameters={
            "type": "object",
            "properties": {"codes": _CODES_PARAM},
            "required": ["codes"],
        },
        executor=_get_quant_score,
    ),
    "compute_indicator": ToolSpec(
        name="compute_indicator",
        description=(
            "Latest value of a single indicator for each instrument. Supports "
            "'ma_angle' (MA slope in degrees) and 'sma'. Honors the requested "
            "period (e.g. 60 for MA60) and freq."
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
            },
            "required": ["codes", "indicator", "period"],
        },
        executor=_compute_indicator,
    ),
    "get_klines": ToolSpec(
        name="get_klines",
        description=(
            "Compact recent OHLCV tail for each instrument: latest close, window "
            "high/low, and the last N bars. Use to inspect recent price action."
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": _CODES_PARAM,
                "freq": _FREQ_PARAM,
                "bars": {
                    "type": "integer",
                    "description": f"Number of recent bars (1-{_MAX_KLINE_BARS}, default {_DEFAULT_KLINE_BARS}).",
                },
            },
            "required": ["codes"],
        },
        executor=_get_klines,
    ),
}


def tool_specs() -> list[ToolSpec]:
    """All registered tools, in declaration order."""
    return list(REGISTRY.values())
