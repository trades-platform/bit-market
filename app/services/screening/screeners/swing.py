"""N-day 涨跌幅 (run-up / draw-down) screener.

Over the most recent ``days`` bars, measures how far the latest close sits above
the window's lowest low (**最大涨幅 / run-up**) and below its highest high
(**最大跌幅 / draw-down**), each as a percentage. The value is anchored to the
latest close (the current price is folded into the extremes, so run-up ``>= 0``
and draw-down ``<= 0``), matching the TUI 涨跌幅 indicator rather than the largest
peak-to-trough swing anywhere in the window.

The ``direction`` choice selects which figure ranks the results: ``rise`` sorts
by the run-up magnitude, ``fall`` by the draw-down magnitude (both descending, so
the top of the list is the biggest move). Optional ``min_value`` / ``max_value``
percent bounds filter on that magnitude; with neither set every instrument is
listed. The snapshot always carries both signed percentages.
"""

from __future__ import annotations

import math
from typing import ClassVar, Literal, Sequence

import pandas as pd
from core_data import Frequency
from pydantic import BaseModel, Field

from app.services.screening.registry import registry
from app.services.screening.screener import ScreenHit


def runup_drawdown(
    highs: Sequence[float], lows: Sequence[float], current: float
) -> tuple[float, float] | None:
    """Return ``(runup, drawdown)`` of ``current`` vs the window, or ``None``.

    Mirrors the TUI-tested ``tui.swing.runup_drawdown``: ``None`` when there is no
    usable data (empty window, non-positive prices, or a bad ``current``). The
    current price is folded into the extremes, so run-up is ``>= 0`` and
    draw-down is ``<= 0``. Returned as signed fractions.
    """
    n = min(len(highs), len(lows))
    if n == 0:
        return None
    try:
        cur = float(current)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(cur) or cur <= 0:
        return None

    min_low = float("inf")
    max_high = float("-inf")
    for i in range(n):
        try:
            h = float(highs[i])
            low = float(lows[i])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(h) or not math.isfinite(low) or h <= 0 or low <= 0:
            continue
        if low < min_low:
            min_low = low
        if h > max_high:
            max_high = h

    if min_low == float("inf") or max_high == float("-inf"):
        return None
    # Fold the latest close into the extremes so run-up >= 0 and draw-down <= 0.
    min_low = min(min_low, cur)
    max_high = max(max_high, cur)
    runup = (cur - min_low) / min_low
    drawdown = (cur - max_high) / max_high
    return runup, drawdown


class SwingParams(BaseModel):
    model_config = {"frozen": True}

    # Look-back window, in bars (trading days on the default daily frequency).
    days: int = Field(default=30, ge=2, le=500)
    # Which figure ranks/filters: run-up (最大涨幅) or draw-down (最大跌幅).
    direction: Literal["rise", "fall"] = "rise"
    # Optional inclusive percent bounds on the selected direction's magnitude.
    # ``None`` means unbounded on that side, so leaving both lists everything.
    min_value: float | None = None
    max_value: float | None = None


class SwingScreener:
    name: ClassVar[str] = "swing"
    label: ClassVar[str] = "涨跌幅"
    description: ClassVar[str] = (
        "在最近 N 天窗口内，按最新收盘价相对区间最低点的最大涨幅、或相对区间最高点的"
        "最大跌幅排序（涨幅≥0、跌幅≤0，锚定最新收盘价，与看板涨跌幅一致）。方向选"
        "「最大涨幅」找拉升、「最大跌幅」找回撤；可填百分比区间筛选，不填则列出全部。"
    )
    params_model: ClassVar[type[BaseModel]] = SwingParams
    min_bars: ClassVar[int] = 2
    cross_sectional: ClassVar[bool] = False
    supported_frequencies: ClassVar[list[str]] = [Frequency.DAILY.value]
    param_ui: ClassVar[dict] = {
        "days": {"label": "天数", "help": "回看的交易日数（2–500），默认 30"},
        "direction": {
            "label": "方向",
            "options": [
                {"value": "rise", "label": "最大涨幅"},
                {"value": "fall", "label": "最大跌幅"},
            ],
        },
        "min_value": {"label": "下限 (%)", "help": "所选方向幅度的下限，如 10 找大涨/大跌，留空不限制"},
        "max_value": {"label": "上限 (%)", "help": "所选方向幅度的上限，留空不限制"},
    }

    def required_bars(self, params: SwingParams, freq: str = Frequency.DAILY.value) -> int:
        return params.days

    def has_usable_data(self, df: pd.DataFrame, params: SwingParams) -> bool:
        if len(df) < params.days or not {"high", "low", "close"}.issubset(df.columns):
            return False
        window = df.iloc[-params.days :]
        try:
            highs = [float(value) for value in window["high"]]
            lows = [float(value) for value in window["low"]]
            close = float(window["close"].iloc[-1])
        except (TypeError, ValueError):
            return False
        prices = [*highs, *lows, close]
        return all(math.isfinite(value) and value > 0 for value in prices)

    def evaluate(
        self, df: pd.DataFrame, params: SwingParams, freq: str = Frequency.DAILY.value
    ) -> ScreenHit | None:
        if not self.has_usable_data(df, params):
            return None

        window = df.iloc[-params.days :]
        highs = window["high"].tolist()
        lows = window["low"].tolist()
        close = window["close"].iloc[-1]

        result = runup_drawdown(highs, lows, float(close))
        if result is None:
            return None
        runup, drawdown = result

        # Score is a magnitude in percent so results sort largest-move first;
        # the snapshot keeps both signed figures for display.
        magnitude = runup * 100 if params.direction == "rise" else abs(drawdown) * 100
        if params.min_value is not None and magnitude < params.min_value:
            return None
        if params.max_value is not None and magnitude > params.max_value:
            return None

        snapshot = {
            "close": round(float(close), 4),
            "runup_pct": round(runup * 100, 4),
            "drawdown_pct": round(drawdown * 100, 4),
            "days": params.days,
            "direction": params.direction,
        }
        return ScreenHit(score=float(magnitude), snapshot=snapshot)


registry.register(SwingScreener())
