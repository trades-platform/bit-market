"""Moving-average cross-state screener.

Uses the shared ``core-ti`` ``ma_cross`` indicator, which returns ``+1`` when
SMA(fast) is at or above SMA(slow) (golden state, i.e. after a golden cross) and
``-1`` otherwise (dead state). The metric is the *signed number of days the
current state has lasted*: a positive value is the number of bars since the most
recent golden cross, a negative value is the number of bars since the most recent
dead cross. The optional ``min_value``/``max_value`` bounds filter by that signed
day count; with no bounds every instrument is listed and ranked by it.
"""

from __future__ import annotations

from typing import ClassVar

import pandas as pd
from core_data import Frequency
from pydantic import BaseModel

from app.services.indicators import get_engine, indicator_column, min_bars_for
from app.services.screening.registry import registry
from app.services.screening.screener import ScreenHit, bars_to_days

#: Fixed moving-average periods; not user-configurable.
_FAST = 20
_SLOW = 60


class MaCrossParams(BaseModel):
    model_config = {"frozen": True}

    # Optional inclusive bounds on the signed cross-state day count. ``None``
    # means unbounded on that side, so leaving both empty lists every instrument.
    min_value: float | None = None
    max_value: float | None = None


class MaCrossScreener:
    name: ClassVar[str] = "ma_cross"
    label: ClassVar[str] = "均线金叉死叉天数"
    description: ClassVar[str] = (
        "基于 core-ti 的 MA20/MA60 金叉死叉状态，统计当前状态已持续的天数"
        "（金叉为正、死叉为负），按天数从大到小排序。可填写数值区间进行筛选，不填则列出全部。"
    )
    params_model: ClassVar[type[BaseModel]] = MaCrossParams
    min_bars: ClassVar[int] = min_bars_for(Frequency.DAILY.value, [_SLOW])
    param_ui: ClassVar[dict] = {
        "min_value": {"label": "下限 (天)", "help": "金叉为正、死叉为负，留空不限制"},
        "max_value": {"label": "上限 (天)", "help": "金叉为正、死叉为负，留空不限制"},
    }

    def required_bars(self, params: MaCrossParams, freq: str = Frequency.DAILY.value) -> int:
        return min_bars_for(freq, [_SLOW])

    def prewarm_indicators(self, params: MaCrossParams) -> list[tuple[str, dict]]:
        """Shared columns to compute once per frame for batch dedup."""
        return [("ma_cross", {"fast": _FAST, "slow": _SLOW})]

    def evaluate(
        self, df: pd.DataFrame, params: MaCrossParams, freq: str = Frequency.DAILY.value
    ) -> ScreenHit | None:
        if len(df) < self.required_bars(params, freq):
            return None

        frame = df.copy()
        engine = get_engine()
        # core-ti ma_cross: +1 when SMA(fast) >= SMA(slow), -1 otherwise, NaN
        # during warm-up. Depends on SMA(fast)/SMA(slow), resolved by the DAG.
        engine.ma_cross(frame, fast=_FAST, slow=_SLOW)
        state_col = indicator_column("ma_cross", fast=_FAST, slow=_SLOW)
        state = frame[state_col]

        latest = state.iloc[-1]
        if pd.isna(latest):
            return None

        # Count consecutive most-recent bars in the same state: that is the
        # number of bars since the cross that started the current state.
        streak = 0
        for value in reversed(state.tolist()):
            if pd.isna(value) or value != latest:
                break
            streak += 1
        # ``latest`` is exactly +1 (golden) or -1 (dead); sign the day count.
        # Intraday bars are scaled to fractional trading days.
        days = int(latest) * bars_to_days(streak, freq)

        if params.min_value is not None and days < params.min_value:
            return None
        if params.max_value is not None and days > params.max_value:
            return None

        snapshot = {
            "state": "golden" if latest > 0 else "dead",
            "days": days,
            "close": round(float(frame["close"].iloc[-1]), 4),
        }
        return ScreenHit(score=float(days), snapshot=snapshot)


registry.register(MaCrossScreener())
