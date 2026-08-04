"""Moving-average angle screener.

Ranks and filters instruments by the angle (in degrees) of a single, user-
selected moving average (MA20 or MA60) on the latest bar. A positive angle means
the moving average is sloping up (bullish momentum); a negative angle means it is
sloping down. The optional ``min_value``/``max_value`` bounds filter by that
angle; with no bounds every instrument is listed and ranked by angle.

The angle comes from the shared ``core-ti`` ``ma_angle`` indicator, which takes
the SMA one-bar delta, normalizes it by ATR, and maps it to degrees via arctan
with a scale factor (library defaults for ``atr_period`` and ``scale`` are used).
"""

from __future__ import annotations

from typing import ClassVar, Literal

import pandas as pd
from core_data import Frequency
from pydantic import BaseModel

from app.services.indicators import get_engine, indicator_column, min_bars_for
from app.services.screening.registry import registry
from app.services.screening.screener import ScreenHit

#: Selectable moving-average periods.
_MA_SHORT = 20
_MA_LONG = 60


class MaAngleParams(BaseModel):
    model_config = {"frozen": True}

    # Which moving average's angle is measured.
    period: Literal[20, 60] = _MA_SHORT
    # Optional inclusive bounds on the angle (degrees). ``None`` means unbounded
    # on that side, so leaving both empty lists every instrument.
    min_value: float | None = None
    max_value: float | None = None


class MaAngleScreener:
    name: ClassVar[str] = "ma_angle"
    label: ClassVar[str] = "均线角度"
    description: ClassVar[str] = (
        "计算所选均线（MA20 或 MA60）最新一根的角度（度，向上为正、向下为负，"
        "经 ATR 标准化），按角度从大到小排序。可填写数值区间进行筛选，不填则列出全部。"
    )
    params_model: ClassVar[type[BaseModel]] = MaAngleParams
    min_bars: ClassVar[int] = min_bars_for(Frequency.DAILY.value, [_MA_LONG])
    param_ui: ClassVar[dict] = {
        "period": {
            "label": "均线",
            "options": [
                {"value": _MA_SHORT, "label": "MA20"},
                {"value": _MA_LONG, "label": "MA60"},
            ],
        },
        "min_value": {"label": "下限 (度)", "help": "角度下限（向上正、向下负），留空不限制"},
        "max_value": {"label": "上限 (度)", "help": "角度上限，留空不限制"},
    }

    def required_bars(self, params: MaAngleParams, freq: str = Frequency.DAILY.value) -> int:
        return min_bars_for(freq, [params.period])

    def prewarm_indicators(self, params: MaAngleParams) -> list[tuple[str, dict]]:
        """Shared columns to compute once per frame for batch dedup."""
        return [("ma_angle", {"ma_period": params.period})]

    def evaluate(
        self, df: pd.DataFrame, params: MaAngleParams, freq: str = Frequency.DAILY.value
    ) -> ScreenHit | None:
        period = params.period
        if len(df) < self.required_bars(params, freq):
            return None

        frame = df.copy()
        engine = get_engine()
        # ``ma_angle`` resolves its SMA/ATR dependencies via the engine DAG; the
        # explicit ``sma`` call guarantees the MA column for the snapshot.
        engine.sma(frame, period=period)
        engine.ma_angle(frame, ma_period=period)
        angle_col = indicator_column("ma_angle", ma_period=period)
        ma_col = indicator_column("sma", period=period)

        angle = frame[angle_col].iloc[-1]
        if pd.isna(angle):
            return None
        angle = float(angle)

        if params.min_value is not None and angle < params.min_value:
            return None
        if params.max_value is not None and angle > params.max_value:
            return None

        ma = frame[ma_col].iloc[-1]
        snapshot = {
            "close": round(float(frame["close"].iloc[-1]), 4),
            "period": period,
            "angle": round(angle, 4),
            "ma": round(float(ma), 4) if pd.notna(ma) else None,
        }
        return ScreenHit(score=angle, snapshot=snapshot)


registry.register(MaAngleScreener())
