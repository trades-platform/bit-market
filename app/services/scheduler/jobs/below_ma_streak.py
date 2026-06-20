"""Built-in job: consecutive close-at/below-MA detector with a hit range.

Demonstrates the job contract: self-validate params at runtime, read klines via
the injected context, and emit a ``payload`` only while the streak falls within
``[lo, hi]``. The streak is the number of most-recent consecutive bars whose
close sits at/below the SMA, computed directly from the kline series on every
run -- it does not depend on prior runs, so missed or extra runs cannot skew it.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
from core_data import Frequency

from app.services.indicators import get_engine, indicator_column
from app.services.scheduler.context import JobContext
from app.services.scheduler.registry import ParamField, job_registry

_MIN_BARS_PAD = 2


@job_registry.job(
    name="below_ma_streak",
    description="Alert when a code closes at/below its SMA for a run of bars within [lo, hi].",
    requires_code=True,
    params=(
        ParamField(
            name="ma_period",
            label="均线周期",
            type="int",
            default=20,
            help="收盘价对比的 SMA 周期（>=1）。",
        ),
        ParamField(
            name="hit_range",
            label="连续区间 [lo, hi]",
            type="int_pair",
            default=(2, 10),
            help="连续收于均线下方的根数落在该闭区间时才告警。",
        ),
    ),
)
async def below_ma_streak(
    ctx: JobContext,
    _state: dict[str, Any] | None,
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

    df = await ctx.kline.fetch(code, freq, bars=period + 60)
    if df is None or len(df) < period + _MIN_BARS_PAD:
        # Insufficient data: nothing to count, emit nothing.
        return {"state": {"streak": 0}, "payload": None}

    frame = df.copy()
    engine = get_engine()
    engine.sma(frame, period=period)
    ma_series = frame[indicator_column("sma", period=period)]
    close_series = frame["close"]

    # Count the most-recent consecutive bars whose close sits at/below the SMA,
    # straight from the series. This is independent of how often the job runs:
    # a missed or extra run cannot change the result.
    streak = 0
    for close_value, ma_value in zip(
        reversed(close_series.tolist()), reversed(ma_series.tolist()), strict=False
    ):
        if pd.isna(ma_value) or float(close_value) > float(ma_value):
            break
        streak += 1

    payload: dict[str, Any] | None = None
    if lo <= streak <= hi:
        payload = {
            "code": code,
            "frequency": freq,
            "ma_period": period,
            "streak": streak,
            "close": round(float(close_series.iloc[-1]), 4),
            "ma": round(float(ma_series.iloc[-1]), 4),
        }
    return {"state": {"streak": streak}, "payload": payload}
