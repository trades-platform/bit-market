"""Dual-gate log-slope momentum screening condition (双斜率门控).

Ported from quant-strategies' champion rotation variant ``dual_slope20_26``
(backtest/strategies/etf_momentum/dual_slope20_26.toml): both the ranking
score and the filter score are ``log_slope`` trend-strength scores —
``(exp(annual × OLS slope of ln(close)) − 1) × R²`` on a quadratic-weighted
fit (weights ramp 1 → 4 from oldest to newest, fit and R² alike). The short
window (default 20 bars) is the primary score and must land in ``(0, 3]``;
the long window (default 26 bars) is the secondary score and must land in
``(0, 10]``. An instrument is a hit only when both gates pass, and hits rank
by the primary score.

``annual`` is the annualisation base in bars per year: 250 on the daily
clock, rescaled by the bar count of a 240-minute session on intraday clocks
(60m → 1000), exactly the clock conversion the source documents. A window
that overflows the annualisation scores +inf in the source, where it counts
as "no valid score" — here it degrades to no-hit, like any other invalid
window (flat, non-positive, or gapped prices).

The top-1 rotation, the 2-bar minimum hold and the pool in the source TOML
are portfolio execution rules; this screener ports the screenable essence —
the dual gate and its ranking score.

The ``mode`` param adds a local (not in the source) diagnostic lane:
``observe`` skips the gate filtering entirely and reports every instrument
whose two window scores are computable — ranked by the primary score, with
each gate's pass flag riding along in the snapshot — so the caps can be
tuned against the raw score distribution instead of trusting the defaults.
"""

from __future__ import annotations

from typing import ClassVar, Literal

import numpy as np
import pandas as pd
from core_data import Frequency
from pydantic import BaseModel, Field

from app.services.screening.registry import registry
from app.services.screening.screener import ScreenHit

#: Bars per trading day for the supported frequencies. A-share sessions run
#: 240 minutes, so the intraday factors are exact; the annualisation base
#: scales by them to keep the calendar-year semantics (60m → 250×4 = 1000).
_BARS_PER_TRADING_DAY: dict[str, int] = {
    Frequency.MINUTE_1.value: 240,
    Frequency.MINUTE_5.value: 48,
    Frequency.MINUTE_15.value: 16,
    Frequency.MINUTE_30.value: 8,
    Frequency.MINUTE_60.value: 4,
    Frequency.HOUR_2.value: 2,
    Frequency.DAILY.value: 1,
}

#: Daily-clock annualisation base of the source's champion configuration.
_ANNUAL_BASE = 250.0


class DualSlopeGateParams(BaseModel):
    model_config = {"frozen": True}

    # The primary (ranking) window in bars; its score must land in (0, primary_max].
    n_primary: int = Field(default=20, ge=2)
    # The secondary (filter) window in bars; its score must land in (0, secondary_max].
    n_secondary: int = Field(default=26, ge=2)
    # Inclusive upper gates; the lower bound 0 is the strategy's essence (a
    # qualifying instrument must have a positive annualised trend × R²).
    primary_max: float = Field(default=3.0, gt=0)
    secondary_max: float = Field(default=10.0, gt=0)
    # ``gate`` is the source's semantics — both gates must pass to hit.
    # ``observe`` is the local diagnostic lane: no filtering, every computable
    # instrument listed with both window scores and per-gate pass flags.
    mode: Literal["gate", "observe"] = "gate"


def _log_slope_score(close: np.ndarray, n: int, annual: float) -> float | None:
    """The ``log_slope`` trend-strength score of the trailing *n* bars.

    ``(exp(annual × slope) − 1) × R²`` from a quadratic-weighted OLS on
    ``ln(close)`` — the division-chain R² (``slope × sxy / syy``) of the
    source kernel, kept so the arithmetic matches it bit for bit. Returns
    ``None`` for incomplete windows, non-positive or non-finite prices, flat
    windows, and overflowing annualisations (the source's +inf lane).
    """
    window = close[-n:]
    if len(window) < n:
        return None
    if not np.isfinite(window).all() or not (window > 0).all():
        return None

    # Quadratic recency weights: the squared linear ramp, 1 → 4 (the site's
    # corrected weighted-slope formula the champion ships with).
    w = np.linspace(1.0, 2.0, n) ** 2
    sw = w.sum()
    x = np.arange(1, n + 1, dtype=float)
    xc = x - (w * x).sum() / sw
    sxx = (w * xc * xc).sum()

    y = np.log(window)
    if y.max() <= y.min():  # flat window: no valid log-slope score
        return None
    yc = y - (w * y).sum() / sw
    sxy = (w * xc * yc).sum()
    syy = (w * yc * yc).sum()
    if not (sxx > 0 and syy > 0):
        return None

    slope = sxy / sxx
    with np.errstate(over="ignore"):
        yearly = np.expm1(annual * slope)  # overflows to inf on glitching windows
    score = yearly * slope * (sxy / syy)
    return float(score) if np.isfinite(score) else None


class DualSlopeGateScreener:
    name: ClassVar[str] = "dual_slope_gate"
    label: ClassVar[str] = "双斜率门控"
    description: ClassVar[str] = (
        "双门控动量(移植冠军策略 dual_slope20_26)：对数收盘价二次加权(近期权重1→4)回归的"
        "年化趋势得分 (exp(annual×斜率)−1)×R²，短窗口(默认20)为主评分、须落在 (0,3]，"
        "长窗口(默认26)为过滤评分、须落在 (0,10]，两门都过才命中并按主评分从大到小排序。"
        "分钟周期按每日bar数换算年化基数(60m→1000)。"
        "模式=观察时不过滤，全部标的按主评分列出，快照带两个窗口得分与各门通过标记，便于调参。"
    )
    params_model: ClassVar[type[BaseModel]] = DualSlopeGateParams
    #: The champion configuration's longest window.
    min_bars: ClassVar[int] = 26
    #: Weekly/monthly clocks have no documented annualisation conversion; skip them.
    supported_frequencies: ClassVar[list[str]] = list(_BARS_PER_TRADING_DAY)
    param_ui: ClassVar[dict] = {
        "n_primary": {"label": "主斜率窗口 (bar)", "help": "主评分(排序得分)的回归窗口，默认20"},
        "n_secondary": {"label": "过滤斜率窗口 (bar)", "help": "过滤评分的回归窗口，默认26"},
        "primary_max": {"label": "主斜率上限", "help": "主评分须落在 (0, 此上限]，默认3"},
        "secondary_max": {"label": "过滤斜率上限", "help": "过滤评分须落在 (0, 此上限]，默认10"},
        "mode": {
            "label": "模式",
            "options": [
                {"value": "gate", "label": "门控筛选"},
                {"value": "observe", "label": "观察(不过滤)"},
            ],
            "help": "门控筛选=两门都过才命中(策略本义)；观察=不过滤，全部标的按主评分排序，"
            "快照含两窗口得分(log_slope_主/滤窗口)与各门通过标记，便于查看原始值与调参",
        },
    }

    def required_bars(self, params: DualSlopeGateParams, freq: str = Frequency.DAILY.value) -> int:  # type: ignore[override]
        return max(params.n_primary, params.n_secondary)

    def evaluate(
        self,
        df: pd.DataFrame,
        params: DualSlopeGateParams,  # type: ignore[override]
        freq: str = Frequency.DAILY.value,
    ) -> ScreenHit | None:
        close = df["close"].to_numpy(dtype=float)
        bars_per_day = _BARS_PER_TRADING_DAY.get(freq)
        if bars_per_day is None or len(close) < self.required_bars(params, freq):
            return None
        annual = _ANNUAL_BASE * bars_per_day

        primary = _log_slope_score(close, params.n_primary, annual)
        secondary = _log_slope_score(close, params.n_secondary, annual)
        if primary is None or secondary is None:
            return None

        primary_pass = 0 < primary <= params.primary_max
        secondary_pass = 0 < secondary <= params.secondary_max
        if params.mode == "gate" and not (primary_pass and secondary_pass):
            return None

        snapshot = {
            f"log_slope_{params.n_primary}": round(primary, 4),
            f"log_slope_{params.n_secondary}": round(secondary, 4),
            "annual": annual,
        }
        if params.mode == "observe":
            # Which gate failed (and on which side of it) — the raw
            # distribution the caps are tuned against.
            snapshot["primary_pass"] = primary_pass
            snapshot["secondary_pass"] = secondary_pass
        return ScreenHit(score=primary, snapshot=snapshot)


registry.register(DualSlopeGateScreener())
