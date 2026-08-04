"""Moving-average angle streak screener.

Counts how long the angle of a single, user-selected moving average (MA20 or
MA60) has kept the same sign. The metric is the *signed number of days the
current run has lasted*: a positive value is the number of bars the angle has
stayed ``> 0`` (rising), a negative value is the number of bars it has stayed
``< 0`` (falling). The optional ``min_value``/``max_value`` bounds filter by that
signed day count; with no bounds every instrument is listed and ranked by it.

The angle comes from the shared ``core-ti`` ``ma_angle`` indicator (SMA one-bar
delta, ATR-normalized, mapped to degrees); the signed run-length is the count of
most-recent consecutive bars sharing the latest non-zero sign.
"""

from __future__ import annotations

from typing import ClassVar, Literal

import pandas as pd
from core_data import Frequency
from pydantic import BaseModel

from app.services.indicators import get_engine, indicator_column, min_bars_for
from app.services.screening.registry import registry
from app.services.screening.screener import ScreenHit, bars_to_days

#: Selectable moving-average periods.
_MA_SHORT = 20
_MA_LONG = 60


class MaAngleStreakParams(BaseModel):
    model_config = {"frozen": True}

    # Which moving average's angle run is measured.
    period: Literal[20, 60] = _MA_SHORT
    # Optional inclusive bounds on the signed run-length day count. ``None``
    # means unbounded on that side, so leaving both empty lists every instrument.
    min_value: float | None = None
    max_value: float | None = None


class MaAngleStreakScreener:
    name: ClassVar[str] = "ma_angle_streak"
    label: ClassVar[str] = "均线角度连续天数"
    description: ClassVar[str] = (
        "统计所选均线（MA20 或 MA60）角度保持同号已持续的天数"
        "（向上为正、向下为负），按天数从大到小排序。可填写数值区间进行筛选，不填则列出全部。"
    )
    params_model: ClassVar[type[BaseModel]] = MaAngleStreakParams
    min_bars: ClassVar[int] = min_bars_for(Frequency.DAILY.value, [_MA_LONG])
    param_ui: ClassVar[dict] = {
        "period": {
            "label": "均线",
            "options": [
                {"value": _MA_SHORT, "label": "MA20"},
                {"value": _MA_LONG, "label": "MA60"},
            ],
        },
        "min_value": {"label": "下限 (天)", "help": "向上为正、向下为负，留空不限制"},
        "max_value": {"label": "上限 (天)", "help": "向上为正、向下为负，留空不限制"},
    }

    def required_bars(
        self, params: MaAngleStreakParams, freq: str = Frequency.DAILY.value
    ) -> int:
        return min_bars_for(freq, [params.period])

    def prewarm_indicators(self, params: MaAngleStreakParams) -> list[tuple[str, dict]]:
        """Shared columns to compute once per frame for batch dedup."""
        return [("ma_angle", {"ma_period": params.period})]

    def evaluate(
        self, df: pd.DataFrame, params: MaAngleStreakParams, freq: str = Frequency.DAILY.value
    ) -> ScreenHit | None:
        period = params.period
        if len(df) < self.required_bars(params, freq):
            return None

        frame = df.copy()
        engine = get_engine()
        engine.ma_angle(frame, ma_period=period)
        angles = frame[indicator_column("ma_angle", ma_period=period)]

        # Signed bar run-length: count the most-recent consecutive bars that
        # share the latest non-zero sign of the angle. ``0`` (flat / not yet
        # warmed up) is treated as no match.
        sign = 0
        bars = 0
        for value in reversed(angles.tolist()):
            if pd.isna(value) or value == 0:
                break
            current = 1 if value > 0 else -1
            if sign == 0:
                sign = current
            elif current != sign:
                break
            bars += 1
        if bars == 0:
            return None

        # Scale the magnitude to (possibly fractional) trading days, keep the sign.
        magnitude = bars_to_days(bars, freq)
        days = magnitude if sign > 0 else -magnitude

        if params.min_value is not None and days < params.min_value:
            return None
        if params.max_value is not None and days > params.max_value:
            return None

        snapshot = {
            "period": period,
            "direction": "up" if sign > 0 else "down",
            "days": days,
            "close": round(float(df["close"].iloc[-1]), 4),
        }
        return ScreenHit(score=float(days), snapshot=snapshot)


registry.register(MaAngleStreakScreener())
