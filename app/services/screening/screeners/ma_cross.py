"""Moving-average state screener.

Classifies an instrument by the current relationship between the fast and slow
moving averages on the latest bar: a *golden* state is the fast MA sitting above
the slow MA (bullish, i.e. after a golden cross), and a *dead* state is the fast
MA below the slow MA (bearish). The score reflects the separation between the two
MAs, so a wider gap ranks higher.
"""

from __future__ import annotations

from typing import ClassVar, Literal

import pandas as pd
from pydantic import BaseModel, Field

from app.services.indicators import get_engine, indicator_column
from app.services.screening.registry import registry
from app.services.screening.screener import ScreenHit

_BUFFER_BARS = 2


class MaCrossParams(BaseModel):
    model_config = {"frozen": True}

    fast: int = Field(default=5, ge=1, le=250)
    slow: int = Field(default=20, ge=2, le=500)
    direction: Literal["golden", "dead"] = "golden"


class MaCrossScreener:
    name: ClassVar[str] = "ma_cross"
    label: ClassVar[str] = "均线多空状态"
    description: ClassVar[str] = (
        "比较快、慢均线在最新K线上的多空关系，按两条均线的间距排序（间距越大越靠前）。"
    )
    params_model: ClassVar[type[BaseModel]] = MaCrossParams
    min_bars: ClassVar[int] = 22
    param_ui: ClassVar[dict] = {
        "fast": {"label": "快线周期", "help": "短周期均线，需小于慢线周期"},
        "slow": {"label": "慢线周期", "help": "长周期均线"},
        "direction": {
            "label": "状态",
            "options": [
                {"value": "golden", "label": "多头 (fast>slow)"},
                {"value": "dead", "label": "空头 (fast<slow)"},
            ],
        },
    }

    def required_bars(self, params: MaCrossParams) -> int:
        return params.slow + _BUFFER_BARS

    def evaluate(self, df: pd.DataFrame, params: MaCrossParams) -> ScreenHit | None:
        if params.fast >= params.slow:
            raise ValueError("'fast' period must be smaller than 'slow' period")
        if len(df) < self.required_bars(params):
            return None

        frame = df.copy()
        engine = get_engine()
        engine.sma(frame, period=params.fast)
        engine.sma(frame, period=params.slow)
        fast_col = indicator_column("sma", period=params.fast)
        slow_col = indicator_column("sma", period=params.slow)

        fast_now = frame[fast_col].iloc[-1]
        slow_now = frame[slow_col].iloc[-1]
        if pd.isna([fast_now, slow_now]).any():
            return None

        # State-based: a golden state is fast above slow on the latest bar (the
        # ongoing condition after a golden cross); dead is the inverse.
        if params.direction == "golden":
            in_state = fast_now > slow_now
        else:
            in_state = fast_now < slow_now
        if not in_state:
            return None

        # Normalize the MA gap by the slow MA so the score is comparable across
        # instruments with different price levels.
        score = abs(fast_now - slow_now) / slow_now if slow_now else 0.0
        snapshot = {
            "fast": round(float(fast_now), 4),
            "slow": round(float(slow_now), 4),
            "close": round(float(frame["close"].iloc[-1]), 4),
            "direction": params.direction,
        }
        return ScreenHit(score=float(score), snapshot=snapshot)


registry.register(MaCrossScreener())
