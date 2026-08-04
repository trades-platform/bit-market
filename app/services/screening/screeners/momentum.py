"""Multi-period momentum screener (slope × R²).

Ranks instruments by a weighted combination of linear-regression slope × R²
(coefficient of determination) across multiple lookback windows.  The algorithm
simultaneously encodes trend direction (slope sign) and stability (R² weighting).

Output:
  - ``score``: cross-sectional z-score of the raw weighted sum (populated by the
    service layer post-processing).
  - ``snapshot``: per-period slope×R² values, 0–10 discrete tier, 4-level
    absolute-momentum signal (strong/bullish/bearish/weak), and the
    pre-normalization raw score.
"""

from __future__ import annotations

from typing import Any, ClassVar

import numpy as np
import pandas as pd
from core_data import Frequency
from pydantic import BaseModel, model_validator

from app.services.screening.registry import registry
from app.services.screening.screener import ScreenHit

# ────────────────────────────────────────────────────────────────────────────────
# Parameters
# ────────────────────────────────────────────────────────────────────────────────

_DEFAULT_PERIODS = [20, 40, 60, 126]
_DEFAULT_WEIGHTS = [1, 2, 3, 4]


class MomentumParams(BaseModel):
    model_config = {"frozen": True}

    periods: list[int] = _DEFAULT_PERIODS
    weights: list[int] = _DEFAULT_WEIGHTS
    abs_filter: bool = True
    abs_window: int = 126

    @model_validator(mode="after")
    def _validate_lengths(self) -> "MomentumParams":
        if len(self.periods) != len(self.weights):
            msg = (
                f"periods and weights must have the same length "
                f"(got {len(self.periods)} vs {len(self.weights)})"
            )
            raise ValueError(msg)
        return self


# ────────────────────────────────────────────────────────────────────────────────
# Core computation
# ────────────────────────────────────────────────────────────────────────────────


def _slope_r2(close: np.ndarray, window: int) -> float | None:
    """Compute ``10000 × slope × R²`` for the trailing *window* bars.

    Price is normalized by the first bar in the window so slope magnitude
    is comparable across instruments with different price levels.

    Returns ``None`` if the window has insufficient data or degenerate series.
    """
    if len(close) < window:
        return None

    y = close[-window:] / close[-window]
    if not np.isfinite(y).all() or y[0] == 0:
        return None

    x = np.arange(1, window + 1, dtype=np.float64)
    x_mean = x.mean()
    y_mean = y.mean()

    x_dev = x - x_mean
    y_dev = y - y_mean

    x_sum_sq = (x_dev**2).sum()
    covariance = (x_dev * y_dev).sum()
    slope = covariance / x_sum_sq

    y_pred = slope * x_dev + y_mean
    ss_res = ((y - y_pred) ** 2).sum()
    ss_tot = (y_dev**2).sum()
    r_squared = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 0.0

    score = 10000.0 * slope * r_squared
    return round(float(score), 4) if np.isfinite(score) else None


# ────────────────────────────────────────────────────────────────────────────────
# Screener class
# ────────────────────────────────────────────────────────────────────────────────


class MomentumScreener:
    name: ClassVar[str] = "momentum"
    label: ClassVar[str] = "动量排名"
    description: ClassVar[str] = (
        "多周期线性回归动量排名。基于各周期的 slope×R²（趋势斜率×拟合优度）做横截面"
        "归一化排序，同时给出 0–10 分层和绝对动量标记。"
    )
    params_model: ClassVar[type[BaseModel]] = MomentumParams
    min_bars: ClassVar[int] = 126  # overridden dynamically by required_bars()
    #: Indicates the service layer should z-score normalize hits after evaluation.
    cross_sectional: ClassVar[bool] = True
    #: Only daily frequency is meaningful for this screener.
    supported_frequencies: ClassVar[list[str]] = [Frequency.DAILY.value]
    param_ui: ClassVar[dict] = {
        "periods": {"label": "周期 (天)", "help": "多周期窗口列表，如 [20,40,60,126]"},
        "weights": {"label": "权重", "help": "对应各周期的权重，如 [1,2,3,4]"},
        "abs_filter": {"label": "绝对动量过滤", "help": "启用双动量闸门：近 N 日涨幅 ≤ 0 标记不可交易"},
        "abs_window": {"label": "绝对动量窗口 (天)", "help": "绝对动量回看天数"},
    }

    def required_bars(
        self, params: MomentumParams, freq: str = Frequency.DAILY.value
    ) -> int:  # type: ignore[override]
        """Dynamic min_bars: max(max(periods), abs_window if enabled).

        Already expressed in the user's own windows, so no frequency floor is
        applied on top; the screener is daily-only anyway.
        """
        max_period = max(params.periods)
        if params.abs_filter:
            return max(max_period, params.abs_window)
        return max_period

    def evaluate(
        self,
        df: pd.DataFrame,
        params: MomentumParams,  # type: ignore[override]
        freq: str = Frequency.DAILY.value,
    ) -> ScreenHit | None:
        """Always returns a ScreenHit for evaluable instruments (never None)."""
        close = df["close"].values.astype(np.float64)
        min_bars = self.required_bars(params, freq)
        if len(close) < min_bars:
            return None

        snapshot: dict[str, Any] = {}
        raw_score = 0.0
        tier = 0

        for period, weight in zip(params.periods, params.weights):
            val = _slope_r2(close, period)
            key = f"momentum_{period}d"
            snapshot[key] = val
            if val is not None:
                raw_score += weight * val
                if val > 0:
                    tier += weight

        snapshot["tier"] = tier

        # Absolute momentum signal (dual momentum gate, multi-level)
        ret_key = f"return_{params.abs_window}d"
        if params.abs_filter:
            window = params.abs_window
            if len(close) >= window and close[-window] != 0:
                cum_return = (close[-1] - close[-window]) / close[-window]
                ret_pct = round(float(cum_return * 100), 4)
                snapshot[ret_key] = ret_pct
                if ret_pct > 10:
                    snapshot["signal"] = "strong"
                elif ret_pct > 0:
                    snapshot["signal"] = "bullish"
                elif ret_pct > -10:
                    snapshot["signal"] = "bearish"
                else:
                    snapshot["signal"] = "weak"
            else:
                snapshot[ret_key] = None
                snapshot["signal"] = "weak"
        else:
            # Filter disabled — no absolute-momentum assessment.
            pass

        return ScreenHit(score=raw_score, snapshot=snapshot)


registry.register(MomentumScreener())
