"""RSRS 动量 (RSRS momentum z-score) screener.

Ports the ``rsrs_momentum`` indicator of ``../quant-strategies`` by reusing the
strategy engine's scorer function (``scorers.rsrs_momentum_score``, called directly
with its ``z_window`` keyword like the source; the registered scorer always uses ``2n``) —
no second formula. Over the last ``n`` bars, the OLS slope β of ``high`` on ``low`` (low is
the regressor) times its R² gives one raw value; the score is the population
z-score of the latest raw value among the last ``m`` raw values, where ``m`` is
``z_window`` (``2n`` when unset, the source default; e.g. ``z_window=120`` is the
source's long ``z120`` reference).

Only the trailing ``n + m`` rows are handed to the scorer: the z of the last bar is
a pure function of its own ``n + m - 1`` rows, so the value is bit-identical to
scoring the full frame. ``n + m`` (the scorer's declared history ``3n`` by default,
``RsrsCashBuffer.preload`` in general) is kept as the warm-up to match the source.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import ClassVar

import numpy as np
import pandas as pd
from core_data import Frequency
from numpy.lib.stride_tricks import sliding_window_view
from pydantic import BaseModel, Field

from app.services.screening.registry import registry
from app.services.screening.screener import ScreenHit
from app.services.strategy.momentum.bars import Bars
from app.services.strategy.momentum.scorers import rsrs_momentum_score


class RsrsMomentumParams(BaseModel):
    model_config = {"frozen": True}

    # Regression window in bars; the default 3n <= 120 keeps every batch's fetch depth unchanged.
    n: int = Field(default=20, ge=2, le=40)
    # z-score reference window M; ``None`` = 2n. 40 + 210 = 250 stays within the 1m..1d fetch
    # floor; on 1w/1M an n + M above 120 deepens a cold fetch.
    z_window: int | None = Field(default=None, ge=2, le=210)
    # Optional inclusive z-score bounds; ``None`` leaves that side open.
    min_value: float | None = Field(default=None, allow_inf_nan=False)
    max_value: float | None = Field(default=None, allow_inf_nan=False)


_NOT_REAL = (bool, np.bool_, complex, np.complexfloating, datetime, timedelta, np.datetime64, np.timedelta64)


def _numeric_column(series: object) -> np.ndarray | None:
    """Return *series* as finite float64, or ``None`` for anything not plainly real."""
    if not isinstance(series, pd.Series):  # duplicate column names yield a DataFrame
        return None
    if series.dtype.kind in "mM" or isinstance(series.dtype, pd.DatetimeTZDtype):
        return None
    if (series.dtype == object or isinstance(series.dtype, pd.CategoricalDtype)) and any(
        isinstance(v, _NOT_REAL) for v in series.astype(object)
    ):
        return None
    try:
        numeric = pd.to_numeric(series, errors="coerce")
        if numeric.dtype.kind not in "iuf":  # bool / complex
            return None
        values = numeric.to_numpy(dtype=float)
    except (TypeError, ValueError, OverflowError):
        return None
    return values if np.isfinite(values).all() else None


def _z_window(params: RsrsMomentumParams) -> int:
    return 2 * params.n if params.z_window is None else params.z_window


def _tail_high_low(df: pd.DataFrame | None, need: int) -> tuple[np.ndarray, np.ndarray] | None:
    """The last ``need`` highs and lows as finite float arrays, or ``None`` if unusable."""
    if df is None or len(df) < need or "high" not in df.columns or "low" not in df.columns:
        return None
    tail = df.iloc[-need:]
    high = _numeric_column(tail["high"])
    low = _numeric_column(tail["low"])
    if high is None or low is None:
        return None
    return high, low


def has_flat_window(values: np.ndarray, n: int, m: int) -> bool:
    """Return ``True`` if any of the trailing ``m`` fit windows of length ``n`` is constant.

    A non-dyadic constant window such as ``0.1`` leaves a ~1e-17 float64 centring
    residual, so ``rsrs_momentum_score``'s ``sll > 0`` alone would return a spurious
    finite z-score. Kept outside ``scorers.py`` so the scorer kernel stays untouched.
    """
    windows = sliding_window_view(values[-(n + m - 1) :], n)
    return bool((windows.max(axis=1) <= windows.min(axis=1)).any())


# Backward-compatible private alias.
_has_flat_window = has_flat_window


class RsrsMomentumScreener:
    name: ClassVar[str] = "rsrs_momentum"
    label: ClassVar[str] = "RSRS 动量"
    description: ClassVar[str] = (
        "RSRS 动量：最近 N 根最高价对最低价 OLS 回归（high on low，以最低价为自变量）的"
        "斜率 β × R²，再对最近 M 个值做 z 分数（M 留空为 2N），按 z 从大到小排序。z > 0 表示"
        "支撑强于近期常态；默认 N=20 与源策略冠军线一致，M=120 即源策略长参照 z120。"
        "可填 z 区间筛选，不填则列出全部。"
    )
    params_model: ClassVar[type[BaseModel]] = RsrsMomentumParams
    min_bars: ClassVar[int] = 60
    cross_sectional: ClassVar[bool] = False
    param_ui: ClassVar[dict] = {
        "n": {
            "label": "窗口 N (bar)",
            "help": "回归窗口根数（2–40），默认 20；需要至少 N+M 根 K 线（M 留空时为 3N），不足的标的跳过",
        },
        "z_window": {
            "label": "标准分窗口 M (bar)",
            "placeholder": "默认 2N",
            "help": (
                "z 分数参照窗口根数（2–210），留空默认 2N；如 N=20、M=120 即 z120 长参照（需 N+M=140 根 K 线）。"
                "日线/分钟线在默认 250 根取数内；周/月线 N+M>120 时冷取自动加深，"
                "但缓存中已有的 120 根浅条目在有效期内不加深，不足的标的跳过"
            ),
        },
        "min_value": {
            "label": "下限 (z)",
            "help": "z 分数下限（闭区间，含等于）；源策略过滤门槛为严格 z > 0.1，留空不限制",
        },
        "max_value": {"label": "上限 (z)", "help": "z 分数上限（闭区间，含等于），留空不限制"},
    }

    def required_bars(self, params: RsrsMomentumParams, freq: str = Frequency.DAILY.value) -> int:
        return params.n + _z_window(params)

    def has_usable_data(self, df: pd.DataFrame, params: RsrsMomentumParams) -> bool:
        return _tail_high_low(df, self.required_bars(params)) is not None

    def evaluate(
        self, df: pd.DataFrame, params: RsrsMomentumParams, freq: str = Frequency.DAILY.value
    ) -> ScreenHit | None:
        n, m = params.n, _z_window(params)
        tail = _tail_high_low(df, n + m)
        if tail is None:
            return None
        high, low = tail
        if has_flat_window(high, n, m) or has_flat_window(low, n, m):
            return None

        high_df = pd.DataFrame({"x": high})
        low_df = pd.DataFrame({"x": low})
        with np.errstate(all="ignore"):
            scores = rsrs_momentum_score(Bars(high_df, high_df, low_df, high_df), n, z_window=params.z_window)
        z = float(scores.iloc[-1, 0])
        if not np.isfinite(z):
            return None
        if params.min_value is not None and z < params.min_value:
            return None
        if params.max_value is not None and z > params.max_value:
            return None
        score = z + 0.0
        return ScreenHit(score=score, snapshot={"rsrs": round(score, 4) + 0.0, "n": n, "z_window": m})


registry.register(RsrsMomentumScreener())
