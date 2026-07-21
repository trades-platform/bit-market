"""Market-data tools: recent klines, latest quote, range stats, constituents.

Namespace: ``market``. All strictly read-only.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pandas as pd
from core_data import get_members as _fetch_members
from core_data import get_quote as _fetch_quote

from app.services.ai_insight.tools.base import (
    _CODES_PARAM,
    _DEFAULT_KLINE_BARS,
    _FREQ_PARAM,
    _MAX_KLINE_BARS,
    _MIN_KLINE_BARS,
    ToolContext,
    ToolError,
    ToolSpec,
    _resolve_codes,
    _resolve_freq,
    register,
)
from app.services.kline.analysis import analyze_range as _analyze_range_stats

#: Markets accepted by ``get_constituents`` (mirrors the /members endpoint).
_CONSTITUENT_MARKETS = ("cn_etf", "cn_index")
_MAX_CONSTITUENTS = 50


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


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _quote_row(frame: pd.DataFrame, code: str) -> Any | None:
    """Return the row for ``code`` from a get_quote DataFrame, or None."""
    if code not in frame.index:
        return None
    row = frame.loc[code]
    if isinstance(row, pd.DataFrame):
        row = row.iloc[0] if not row.empty else None
    return row


def _quote_fields(row: Any) -> tuple[float | None, float | None, Any]:
    price = _num(row.get("price"))
    if price is None:
        price = _num(row.get("close"))
    change_pct = _num(row.get("change_pct"))
    if change_pct is None:
        change_pct = _num(row.get("ratio"))
    return price, change_pct, row.get("name")


async def _get_quote(ctx: ToolContext, codes: Any, **_: Any) -> dict[str, Any]:
    wanted = _resolve_codes(ctx, codes)
    try:
        batch = await asyncio.to_thread(_fetch_quote, wanted)
    except Exception:
        batch = None
    frame = batch if isinstance(batch, pd.DataFrame) else None

    results: dict[str, Any] = {}
    for code in wanted:
        if frame is not None:
            row = _quote_row(frame, code)
        else:
            # Older core-data returns a per-symbol Series; fetch each singly so
            # one shared Series is never reused across codes.
            try:
                row = await asyncio.to_thread(_fetch_quote, code)
            except Exception:
                row = None
            if isinstance(row, pd.DataFrame):
                row = _quote_row(row, code)
        if row is None:
            results[code] = {"error": "no data available"}
            continue
        price, change_pct, name = _quote_fields(row)
        if price is None:
            results[code] = {"error": "no data available"}
            continue
        results[code] = {
            "name": ctx.owned.get(code) or (str(name) if name is not None else code),
            "price": round(price, 4),
            "change_pct": round(change_pct, 4) if change_pct is not None else None,
        }
    return results


async def _analyze_range(
    ctx: ToolContext, codes: Any, freq: Any = None, bars: Any = None, **_: Any
) -> dict[str, Any]:
    wanted = _resolve_codes(ctx, codes)
    resolved_freq = _resolve_freq(freq)
    n: int | None
    if bars in (None, ""):
        n = None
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
        frame = df.tail(n) if n else df
        stats = _analyze_range_stats(frame)
        results[code] = {"freq": resolved_freq, **stats.model_dump()}
    return results


async def _get_constituents(
    ctx: ToolContext,
    code: Any = None,
    market: Any = None,
    limit: Any = None,
    **_: Any,
) -> dict[str, Any]:
    if not isinstance(code, str) or not code.strip():
        raise ToolError("`code` must be an index / ETF code")
    resolved_market = market or "cn_index"
    if resolved_market not in _CONSTITUENT_MARKETS:
        raise ToolError(
            f"unsupported market '{resolved_market}'; allowed: "
            f"{', '.join(_CONSTITUENT_MARKETS)}"
        )
    source = "eastmoney" if resolved_market == "cn_etf" else ["tdx", "eastmoney"]
    if limit in (None, ""):
        n = _MAX_CONSTITUENTS
    else:
        try:
            n = int(limit)
        except (TypeError, ValueError):
            raise ToolError("`limit` must be an integer")
        n = max(1, min(_MAX_CONSTITUENTS, n))

    try:
        df = await asyncio.to_thread(
            _fetch_members, code.strip(), market=resolved_market, source=source
        )
    except Exception:
        return {"code": code, "market": resolved_market, "members": []}

    members: list[dict[str, Any]] = []
    if df is not None and not getattr(df, "empty", True):
        for _idx, row in df.iterrows():
            weight = _num(row.get("weight"))
            members.append(
                {
                    "code": str(row.get("code", "")).strip(),
                    "name": str(row.get("name", "")).strip(),
                    "weight": round(weight, 4) if weight is not None else None,
                }
            )
            if len(members) >= n:
                break
    return {"code": code, "market": resolved_market, "members": members}


register(
    ToolSpec(
        name="get_klines",
        description=(
            "market: compact recent OHLCV tail for each instrument: latest close, "
            "window high/low, and the last N bars. Use to inspect recent price action."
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
    )
)

register(
    ToolSpec(
        name="get_quote",
        description=(
            "market: latest price and intraday change percent snapshot for each "
            "instrument. Use for the current price, not history."
        ),
        parameters={
            "type": "object",
            "properties": {"codes": _CODES_PARAM},
            "required": ["codes"],
        },
        executor=_get_quote,
    )
)

register(
    ToolSpec(
        name="analyze_range",
        description=(
            "market: summary statistics over a recent window for each instrument "
            "(change %, amplitude %, average price, total volume, window high/low). "
            "Optionally limit the window with `bars`."
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": _CODES_PARAM,
                "freq": _FREQ_PARAM,
                "bars": {
                    "type": "integer",
                    "description": f"Window length in bars (1-{_MAX_KLINE_BARS}); default the full fetched window.",
                },
            },
            "required": ["codes"],
        },
        executor=_analyze_range,
    )
)

register(
    ToolSpec(
        name="get_constituents",
        description=(
            "market: top constituents (members) of a single ETF or A-share index, "
            "with weights when available. Use to see what an index/ETF holds."
        ),
        parameters={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "The ETF or index code, e.g. 000300 or 510300.",
                },
                "market": {
                    "type": "string",
                    "enum": list(_CONSTITUENT_MARKETS),
                    "description": "cn_index (default) or cn_etf.",
                },
                "limit": {
                    "type": "integer",
                    "description": f"Max members to return (1-{_MAX_CONSTITUENTS}).",
                },
            },
            "required": ["code"],
        },
        executor=_get_constituents,
    )
)
