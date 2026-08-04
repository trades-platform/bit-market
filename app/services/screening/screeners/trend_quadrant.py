"""Trend-quadrant multi-frequency screener.

Reproduces the two-dimensional trend analysis as a screener: it blends the
ATR-normalized ``ma_angle`` of MA20 and MA60 across the 120min and daily
frequencies with fixed weights and classifies the result into one of four
quadrants from the signs of the two scores.

    short = 0.3 · ma_angle(MA20, 120min) + 0.7 · ma_angle(MA20, daily)
    long  = 0.3 · ma_angle(MA60, 120min) + 0.7 · ma_angle(MA60, daily)

The primary score is ``long`` so results rank by long-horizon trend strength; the
``short``/``long`` values, the quadrant label, and the per-frequency MA20/MA60
angles are carried in the snapshot. The blend/classify/angle primitives are
shared with the AI-insight tools via ``app.services.analysis.scoring`` so the two
surfaces stay numerically identical.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

import pandas as pd
from core_data import Frequency
from pydantic import BaseModel

from app.services.analysis.scoring import blend, classify, ma_angles
from app.services.indicators import min_bars_for
from app.services.screening.registry import registry
from app.services.screening.screener import ScreenHit

#: Frequencies blended into every score (intraday first, then daily).
_INTRADAY_FREQUENCY = Frequency.HOUR_2.value
_DAILY_FREQUENCY = Frequency.DAILY.value
#: Longest MA window blended into the score (see ``ma_angles``).
_MA_LONG = 60


class TrendQuadrantParams(BaseModel):
    model_config = {"frozen": True}


class TrendQuadrantScreener:
    name: ClassVar[str] = "trend_quadrant"
    label: ClassVar[str] = "趋势象限"
    description: ClassVar[str] = (
        "融合 120 分钟与日线的 MA20/MA60 角度（经 ATR 标准化，权重 0.3/0.7），"
        "得出短期、长期两个趋势分，并按符号划入四象限。按长期趋势分从大到小排序。"
    )
    params_model: ClassVar[type[BaseModel]] = TrendQuadrantParams
    min_bars: ClassVar[int] = min_bars_for(_DAILY_FREQUENCY, [_MA_LONG])
    #: Multi-frequency: the service fetches both and passes them together.
    frequencies: ClassVar[tuple[str, ...]] = (_INTRADAY_FREQUENCY, _DAILY_FREQUENCY)

    def required_bars(
        self, params: TrendQuadrantParams, freq: str = _DAILY_FREQUENCY
    ) -> int:
        return min_bars_for(freq, [_MA_LONG])

    def prewarm_indicators(self, params: TrendQuadrantParams) -> list[tuple[str, dict]]:
        """Shared columns to compute once per frame (both frequencies) for dedup."""
        return [("ma_angle", {"ma_period": 20}), ("ma_angle", {"ma_period": 60})]

    def evaluate_multi(
        self, frames: Mapping[str, pd.DataFrame], params: TrendQuadrantParams
    ) -> ScreenHit | None:
        intraday_df = frames.get(_INTRADAY_FREQUENCY)
        daily_df = frames.get(_DAILY_FREQUENCY)
        if intraday_df is None or daily_df is None:
            return None
        intraday = ma_angles(intraday_df)
        daily = ma_angles(daily_df)
        if intraday is None or daily is None:
            return None

        short = blend(intraday[0], daily[0])
        long = blend(intraday[1], daily[1])
        snapshot = {
            "short": round(short, 4),
            "long": round(long, 4),
            "quadrant": classify(short, long),
            "intraday": {
                "ma20": round(intraday[0], 4),
                "ma60": round(intraday[1], 4),
            },
            "daily": {
                "ma20": round(daily[0], 4),
                "ma60": round(daily[1], 4),
            },
        }
        return ScreenHit(score=round(long, 4), snapshot=snapshot)


registry.register(TrendQuadrantScreener())

