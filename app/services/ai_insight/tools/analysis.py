"""Analysis tools: quant score plus reads of the scheduler's persisted scans.

Namespace: ``analysis``. ``get_quant_score`` computes a blended MA-angle read
live; ``list_trend_states`` and ``list_ma_proximity_states`` return the
scheduler's pre-warmed scan rows (cheap owner-scoped DB reads) rather than
recomputing from klines.
"""

from __future__ import annotations

from typing import Any

from app.crud import ma_proximity_state as ma_prox_crud
from app.crud import trend_state as trend_crud
from app.services.ai_insight.tools.base import (
    _CODES_PARAM,
    _DEFAULT_FREQUENCY,
    _INTRADAY_FREQUENCY,
    ToolContext,
    ToolSpec,
    _require_user,
    _resolve_codes,
    _resolve_codes_or_owned,
    register,
)
from app.services.analysis.scoring import blend, classify, ma_angles

_TREND_TIMEFRAMES = ("2h", "1d", "1w", "1m")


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


def _round(value: Any) -> float | None:
    return round(float(value), 4) if value is not None else None


async def _list_trend_states(ctx: ToolContext, codes: Any = None, **_: Any) -> dict[str, Any]:
    _require_user(ctx)
    wanted = _resolve_codes_or_owned(ctx, codes)
    rows = await trend_crud.list_by_codes(ctx.session, wanted)
    by_code = {row.code: row for row in rows}

    results: dict[str, Any] = {}
    for code in wanted:
        row = by_code.get(code)
        if row is None:
            results[code] = {"error": "no scan available"}
            continue
        timeframes: dict[str, Any] = {}
        for tf in _TREND_TIMEFRAMES:
            streak = getattr(row, f"streak_{tf}", None)
            if streak is None:
                continue
            timeframes[tf] = {
                "streak": int(streak),
                "score": _round(getattr(row, f"s_{tf}", None)),
                "ma20": _round(getattr(row, f"ma20_{tf}", None)),
                "ma60": _round(getattr(row, f"ma60_{tf}", None)),
            }
        results[code] = {
            "name": ctx.owned.get(code, code),
            "as_of": str(row.as_of)[:19] if row.as_of is not None else None,
            "timeframes": timeframes,
        }
    return results


async def _list_ma_proximity_states(
    ctx: ToolContext, codes: Any = None, **_: Any
) -> dict[str, Any]:
    _require_user(ctx)
    wanted = _resolve_codes_or_owned(ctx, codes)
    rows = await ma_prox_crud.list_by_codes(ctx.session, wanted)
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        grouped.setdefault(row.code, {})[row.timeframe] = {
            "close": _round(row.close),
            "ma20": _round(row.ma20),
            "ma60": _round(row.ma60),
            "dist_ma20_pct": _round(row.dist_ma20),
            "dist_ma60_pct": _round(row.dist_ma60),
            "conv_ma20": int(row.conv_ma20),
            "conv_ma60": int(row.conv_ma60),
            "ma20_angle": _round(row.ma20_angle),
            "ma60_angle": _round(row.ma60_angle),
        }

    results: dict[str, Any] = {}
    for code in wanted:
        timeframes = grouped.get(code)
        if not timeframes:
            results[code] = {"error": "no scan available"}
            continue
        results[code] = {"name": ctx.owned.get(code, code), "timeframes": timeframes}
    return results


register(
    ToolSpec(
        name="get_quant_score",
        description=(
            "analysis: blended MA-angle quant score (short/long horizon), trend "
            "quadrant (1-4) and MA20/MA60 snapshot for each instrument. Use for an "
            "overall trend read."
        ),
        parameters={
            "type": "object",
            "properties": {"codes": _CODES_PARAM},
            "required": ["codes"],
        },
        executor=_get_quant_score,
    )
)

register(
    ToolSpec(
        name="list_trend_states",
        description=(
            "analysis: the scheduler's precomputed multi-timeframe trend streaks "
            "(2h/1d/1w/1M) for the caller's instruments — signed streak length, "
            "score and MA20/MA60 per timeframe. Cheap; prefer over recomputing. "
            "Omit `codes` for all your instruments; codes with no scan are reported."
        ),
        parameters={
            "type": "object",
            "properties": {"codes": _CODES_PARAM},
            "required": [],
        },
        executor=_list_trend_states,
    )
)

register(
    ToolSpec(
        name="list_ma_proximity_states",
        description=(
            "analysis: the scheduler's precomputed MA-proximity scan for the "
            "caller's instruments — distance to MA20/MA60 (%), convergence bars and "
            "MA angles per timeframe. Cheap; prefer over recomputing. Omit `codes` "
            "for all your instruments; codes with no scan are reported."
        ),
        parameters={
            "type": "object",
            "properties": {"codes": _CODES_PARAM},
            "required": [],
        },
        executor=_list_ma_proximity_states,
    )
)
