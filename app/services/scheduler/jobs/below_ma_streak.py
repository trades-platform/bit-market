"""Built-in job: consecutive close-at/below-MA detector with a hit range.

Demonstrates the job contract: self-validate params at runtime, read klines via
the injected context, carry a consecutive-hit counter in ``state`` across runs,
and emit a ``payload`` only while the streak falls within ``[lo, hi]``.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
from core_data import Frequency

from app.services.indicators import get_engine, indicator_column
from app.services.scheduler.context import JobContext
from app.services.scheduler.registry import job_registry

_MIN_BARS_PAD = 2


@job_registry.job(
    name="below_ma_streak",
    description="Alert when a code closes at/below its SMA for a run of bars within [lo, hi].",
)
async def below_ma_streak(
    ctx: JobContext,
    state: dict[str, Any] | None,
    *,
    code: str | None = None,
    frequency: str,
    ma_period: int = 20,
    hit_range: list[int] | tuple[int, int] = (2, 10),
    **_: Any,
) -> dict[str, Any]:
    # --- runtime self-validation (no declarative schema) ---
    freq = Frequency(frequency).value
    if not code:
        raise ValueError("below_ma_streak requires a `code`")
    period = int(ma_period)
    if period < 1:
        raise ValueError("`ma_period` must be >= 1")
    lo, hi = int(hit_range[0]), int(hit_range[1])
    if lo < 1 or hi < lo:
        raise ValueError("`hit_range` must satisfy 1 <= lo <= hi")

    streak = int((state or {}).get("streak", 0))

    df = await ctx.kline.fetch(code, freq, bars=period + 60)
    if df is None or len(df) < period + _MIN_BARS_PAD:
        # Insufficient data: preserve the counter, emit nothing.
        return {"state": {"streak": streak}, "payload": None}

    frame = df.copy()
    engine = get_engine()
    engine.sma(frame, period=period)
    ma_value = frame[indicator_column("sma", period=period)].iloc[-1]
    if pd.isna(ma_value):
        return {"state": {"streak": streak}, "payload": None}

    close = float(frame["close"].iloc[-1])
    ma = float(ma_value)
    streak = streak + 1 if close <= ma else 0

    payload: dict[str, Any] | None = None
    if lo <= streak <= hi:
        payload = {
            "code": code,
            "frequency": freq,
            "ma_period": period,
            "streak": streak,
            "close": round(close, 4),
            "ma": round(ma, 4),
        }
    return {"state": {"streak": streak}, "payload": payload}
