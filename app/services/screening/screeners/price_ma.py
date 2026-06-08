"""Price-vs-moving-average streak screener.

Counts how many consecutive most-recent bars the close has stayed on one side
of a moving average: an *above* run is the close holding above the MA (bullish),
a *below* run is the close staying under it (bearish). The score is the streak
length in bars, so the longest-standing trends rank highest. The moving average
itself comes from the shared ``core-ti`` engine.
"""

from __future__ import annotations

from typing import ClassVar, Literal

import pandas as pd
from pydantic import BaseModel, Field

from app.services.indicators import get_engine, indicator_column
from app.services.screening.registry import registry
from app.services.screening.screener import ScreenHit

_BUFFER_BARS = 2
#: Fixed moving-average periods; not user-configurable.
_MA_SHORT = 20
_MA_LONG = 60


class PriceMaParams(BaseModel):
    model_config = {"frozen": True}

    direction: Literal["above", "below"] = "above"
    min_days: int = Field(default=1, ge=1, le=500)


class PriceMaScreener:
    name: ClassVar[str] = "price_ma"
    label: ClassVar[str] = "价格均线天数"
    description: ClassVar[str] = (
        "统计最新收盘价连续同时站在 MA20 与 MA60 上方（或下方）的天数，按连续天数排序（天数越多越靠前）。"
    )
    params_model: ClassVar[type[BaseModel]] = PriceMaParams
    min_bars: ClassVar[int] = _MA_LONG + _BUFFER_BARS
    param_ui: ClassVar[dict] = {
        "direction": {
            "label": "状态",
            "options": [
                {"value": "above", "label": "上方 (close>MA20且>MA60)"},
                {"value": "below", "label": "下方 (close<MA20且<MA60)"},
            ],
        },
        "min_days": {"label": "最少天数", "help": "连续天数达到该值才算命中"},
    }

    def required_bars(self, params: PriceMaParams) -> int:
        # Need the long MA to warm up plus enough trailing bars for the streak.
        return _MA_LONG + _BUFFER_BARS + params.min_days

    def evaluate(self, df: pd.DataFrame, params: PriceMaParams) -> ScreenHit | None:
        if len(df) < _MA_LONG + _BUFFER_BARS:
            return None

        frame = df.copy()
        engine = get_engine()
        engine.sma(frame, period=_MA_SHORT)
        engine.sma(frame, period=_MA_LONG)
        short_col = indicator_column("sma", period=_MA_SHORT)
        long_col = indicator_column("sma", period=_MA_LONG)

        close = frame["close"]
        ma_short = frame[short_col]
        ma_long = frame[long_col]
        # NaN MA (warm-up) compares False, naturally ending the streak there.
        if params.direction == "above":
            in_state = (close > ma_short) & (close > ma_long)
        else:
            in_state = (close < ma_short) & (close < ma_long)

        # Must currently be in state on the latest bar.
        if not bool(in_state.iloc[-1]):
            return None

        # Count consecutive in-state bars back from the latest.
        streak = 0
        for flag in reversed(in_state.tolist()):
            if flag:
                streak += 1
            else:
                break

        if streak < params.min_days:
            return None

        snapshot = {
            "close": round(float(close.iloc[-1]), 4),
            "ma20": round(float(ma_short.iloc[-1]), 4),
            "ma60": round(float(ma_long.iloc[-1]), 4),
            "direction": params.direction,
            "days": streak,
        }
        return ScreenHit(score=float(streak), snapshot=snapshot)


registry.register(PriceMaScreener())
