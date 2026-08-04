"""Bollinger %B screener.

Scores each instrument by the latest bar's Bollinger %B —
``(close - lower) / (upper - lower)`` — with the bands supplied by the shared
``core-ti`` engine. %B locates the close within its bands: ~1 hugs the upper band
(strong / overbought), ~0 hugs the lower band (weak / oversold), and it may fall
below 0 or rise above 1 when price pierces a band (not clamped, since those
extremes are the interesting hits). The optional ``min_value``/``max_value``
bounds filter by %B; with no bounds every instrument is listed and ranked by %B.
Column names are resolved from the engine, never hardcoded.
"""

from __future__ import annotations

from typing import ClassVar, Literal

import pandas as pd
from core_data import Frequency
from core_ti.schema import resolve_output_names
from pydantic import BaseModel

from app.services.indicators import get_engine, min_bars_for
from app.services.screening.registry import registry
from app.services.screening.screener import ScreenHit

#: Selectable middle-band periods; the longest drives the declared ``min_bars``.
_PERIOD_SHORT = 20
_PERIOD_LONG = 60


class BollPercentBParams(BaseModel):
    model_config = {"frozen": True}

    # Middle-band moving-average period.
    period: Literal[20, 60] = _PERIOD_SHORT
    # Standard-deviation multiplier for the band half-width.
    std: Literal[1.5, 2.0, 2.5] = 2.0
    # Optional inclusive %B bounds. ``None`` means unbounded on that side, so
    # leaving both empty lists every instrument.
    min_value: float | None = None
    max_value: float | None = None


class BollPercentBScreener:
    name: ClassVar[str] = "boll_percent_b"
    label: ClassVar[str] = "布林带 %B"
    description: ClassVar[str] = (
        "按最新一根 K 线的布林带 %B =（收盘−下轨）/（上轨−下轨）排序：接近 1 贴上轨"
        "（偏强/超买）、接近 0 贴下轨（偏弱/超卖），可低于 0 或高于 1。可填写 %B 区间"
        "筛选，不填则列出全部。"
    )
    params_model: ClassVar[type[BaseModel]] = BollPercentBParams
    min_bars: ClassVar[int] = min_bars_for(Frequency.DAILY.value, [_PERIOD_LONG])
    param_ui: ClassVar[dict] = {
        "period": {
            "label": "周期",
            "options": [
                {"value": _PERIOD_SHORT, "label": "20"},
                {"value": _PERIOD_LONG, "label": "60"},
            ],
        },
        "std": {
            "label": "标准差倍数",
            "options": [
                {"value": 1.5, "label": "1.5"},
                {"value": 2.0, "label": "2.0"},
                {"value": 2.5, "label": "2.5"},
            ],
        },
        "min_value": {"label": "下限 (%B)", "help": "%B 下限，如 0.95 找贴上轨，留空不限制"},
        "max_value": {"label": "上限 (%B)", "help": "%B 上限，如 0.05 找贴下轨，留空不限制"},
    }

    def required_bars(self, params: BollPercentBParams, freq: str = Frequency.DAILY.value) -> int:
        return min_bars_for(freq, [params.period])

    def prewarm_indicators(self, params: BollPercentBParams) -> list[tuple[str, dict]]:
        """Shared columns to compute once per frame for batch dedup."""
        return [("bb", {"period": params.period, "std": params.std})]

    def evaluate(
        self, df: pd.DataFrame, params: BollPercentBParams, freq: str = Frequency.DAILY.value
    ) -> ScreenHit | None:
        if len(df) < self.required_bars(params, freq):
            return None

        frame = df.copy()
        engine = get_engine()
        engine.bb(frame, period=params.period, std=params.std)
        upper_col, mid_col, lower_col = resolve_output_names(
            engine.get_indicator("bb").outputs,
            {"period": params.period, "std": params.std},
        )

        upper = frame[upper_col].iloc[-1]
        mid = frame[mid_col].iloc[-1]
        lower = frame[lower_col].iloc[-1]
        # Warm-up bars leave the bands undefined.
        if pd.isna(upper) or pd.isna(lower):
            return None
        width = float(upper) - float(lower)
        # A flat/halted window collapses the bands; %B would divide by zero.
        if width == 0:
            return None

        close = float(frame["close"].iloc[-1])
        # Not clamped: a close that pierces a band pushes %B below 0 / above 1,
        # which is exactly the extreme we want to surface.
        percent_b = (close - float(lower)) / width

        if params.min_value is not None and percent_b < params.min_value:
            return None
        if params.max_value is not None and percent_b > params.max_value:
            return None

        snapshot = {
            "close": round(close, 4),
            "percent_b": round(percent_b, 4),
            "upper": round(float(upper), 4),
            "mid": round(float(mid), 4),
            "lower": round(float(lower), 4),
            "period": params.period,
            "std": params.std,
        }
        return ScreenHit(score=float(percent_b), snapshot=snapshot)


registry.register(BollPercentBScreener())
