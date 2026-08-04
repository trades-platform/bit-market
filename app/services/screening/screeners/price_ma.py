"""Price-vs-moving-average streak screener.

Counts how many consecutive most-recent bars the close has stayed on one side of
a single, user-selected moving average (MA20 or MA60): a positive streak means
the close holds above the MA (bullish), a negative streak means it stays below
(bearish). The optional ``min_value``/``max_value`` bounds filter by that signed
streak; with no bounds every instrument is listed and ranked by streak. The
moving average comes from the shared ``core-ti`` engine.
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


class PriceMaParams(BaseModel):
    model_config = {"frozen": True}

    # Which moving average the close is compared against.
    period: Literal[20, 60] = _MA_SHORT
    # Optional inclusive bounds on the signed streak (days). ``None`` means
    # unbounded on that side, so leaving both empty lists every instrument.
    min_value: float | None = None
    max_value: float | None = None


class PriceMaScreener:
    name: ClassVar[str] = "price_ma"
    label: ClassVar[str] = "价格均线天数"
    description: ClassVar[str] = (
        "统计收盘价连续站在所选均线（MA20 或 MA60）同一侧的天数（上方为正、"
        "下方为负），按天数从大到小排序。可填写数值区间进行筛选，不填则列出全部。"
    )
    params_model: ClassVar[type[BaseModel]] = PriceMaParams
    min_bars: ClassVar[int] = min_bars_for(Frequency.DAILY.value, [_MA_LONG])
    param_ui: ClassVar[dict] = {
        "period": {
            "label": "均线",
            "options": [
                {"value": _MA_SHORT, "label": "MA20"},
                {"value": _MA_LONG, "label": "MA60"},
            ],
        },
        "min_value": {"label": "下限 (天)", "help": "连续天数下限（上方正、下方负），留空不限制"},
        "max_value": {"label": "上限 (天)", "help": "连续天数上限，留空不限制"},
    }

    def required_bars(self, params: PriceMaParams, freq: str = Frequency.DAILY.value) -> int:
        return min_bars_for(freq, [params.period])

    def prewarm_indicators(self, params: PriceMaParams) -> list[tuple[str, dict]]:
        """Shared columns to compute once per frame for batch dedup."""
        return [("sma", {"period": params.period})]

    def evaluate(
        self, df: pd.DataFrame, params: PriceMaParams, freq: str = Frequency.DAILY.value
    ) -> ScreenHit | None:
        period = params.period
        if len(df) < self.required_bars(params, freq):
            return None

        frame = df.copy()
        engine = get_engine()
        engine.sma(frame, period=period)
        ma_col = indicator_column("sma", period=period)

        close = frame["close"]
        ma = frame[ma_col]
        if pd.isna(ma.iloc[-1]):
            return None

        # NaN MA (warm-up) compares False, naturally ending the streak there.
        above = close > ma
        below = close < ma
        if bool(above.iloc[-1]):
            flags, sign = above, 1
        elif bool(below.iloc[-1]):
            flags, sign = below, -1
        else:
            flags, sign = None, 0

        streak = 0
        if flags is not None:
            for flag in reversed(flags.tolist()):
                if flag:
                    streak += 1
                else:
                    break
        # Intraday bars are scaled to fractional trading days.
        days = sign * bars_to_days(streak, freq)

        if params.min_value is not None and days < params.min_value:
            return None
        if params.max_value is not None and days > params.max_value:
            return None

        snapshot = {
            "close": round(float(close.iloc[-1]), 4),
            "period": period,
            "ma": round(float(ma.iloc[-1]), 4),
            "days": days,
        }
        return ScreenHit(score=float(days), snapshot=snapshot)


registry.register(PriceMaScreener())
