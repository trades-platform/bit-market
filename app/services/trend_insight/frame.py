"""Per-bar trend table: scorer values, trailing percentiles, changes and sign streaks.

Every column at bar ``t`` depends only on bars ``<= t`` and on fixed-size windows (no running
accumulators), so ``compute(bars[:k])`` equals the first ``k`` rows of ``compute(bars)``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

from app.services.strategy.momentum.bars import Bars
from app.services.strategy.momentum.errors import ConfigurationError
from app.services.strategy.momentum.scorers import get_scorer
from app.services.trend_insight.profile import TrendProfile

FIELDS = ("value", "pct", "pct_n", "chg", "streak")
_CHUNK = 4096


@dataclass(frozen=True, eq=False)
class TrendFrame:
    """One row per bar; columns ``(key, field)`` for every indicator plus ``("_", "close")``."""

    profile: TrendProfile
    data: pd.DataFrame

    def __len__(self) -> int:
        return len(self.data)

    def column(self, key: str, fld: str) -> np.ndarray:
        return self.data[(key, fld)].to_numpy(dtype=float)

    @property
    def close(self) -> np.ndarray:
        return self.data[("_", "close")].to_numpy(dtype=float)


def rolling_percentile(x, window: int, min_periods: int) -> tuple[np.ndarray, np.ndarray]:
    """Trailing mid-rank percentile ``(pct, n)`` of each value within its own window.

    ``pct[t] = (#{v < x_t} + 0.5 #{v == x_t}) / n_t`` over the non-NaN ``v`` in ``x[t-W+1..t]``
    (+inf ranks highest); NaN when ``x_t`` is NaN or ``n_t < min_periods``. ``n`` is ``n_t``.
    """
    x = np.asarray(x, dtype=float)
    size = len(x)
    pct = np.full(size, np.nan)
    count = np.zeros(size, dtype=np.int64)
    if size == 0:
        return pct, count
    padded = np.concatenate([np.full(window - 1, np.nan), x])
    windows = sliding_window_view(padded, window)
    for k0 in range(0, size, _CHUNK):
        win = windows[k0:k0 + _CHUNK]
        cur = x[k0:k0 + _CHUNK, None]
        n = (~np.isnan(win)).sum(axis=1)
        less = (win < cur).sum(axis=1)
        equal = (win == cur).sum(axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            p = (less + 0.5 * equal) / n
        ok = (n >= min_periods) & ~np.isnan(cur[:, 0])
        pct[k0:k0 + len(win)] = np.where(ok, p, np.nan)
        count[k0:k0 + len(win)] = n
    return pct, count


def _change(values: np.ndarray, lag: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) > lag:
        now, then = values[lag:], values[:-lag]
        ok = np.isfinite(now) & np.isfinite(then)
        with np.errstate(invalid="ignore", over="ignore"):
            out[lag:] = np.where(ok, now - then, np.nan)
    return out


def sign(value: float) -> int:
    """+1 above zero, -1 at or below (zero sides with the falling half, as ``scoring.classify``)."""
    return 1 if value > 0 else -1


def _streak(values: np.ndarray) -> np.ndarray:
    out = np.full(len(values), np.nan)
    run, last = 0, 0
    for i, v in enumerate(values):
        if math.isnan(v):
            run, last = 0, 0
            continue
        s = sign(v)
        run = run + 1 if s == last else 1
        last = s
        out[i] = run
    return out


def compute(bars: Bars, profile: TrendProfile) -> TrendFrame:
    """The trend table of a single-column :class:`Bars` under ``profile``."""
    if bars.close.shape[1] != 1:
        raise ConfigurationError(f"trend frames take single-column bars, got {bars.close.shape[1]} columns")
    columns: dict[tuple[str, str], np.ndarray] = {}
    for ind in profile.indicators:
        value = get_scorer(ind.scorer)(bars, ind.n, ind.params).iloc[:, 0].to_numpy(dtype=float)
        pct, n = rolling_percentile(value, profile.percentile_window, profile.percentile_min_periods)
        columns[(ind.key, "value")] = value
        columns[(ind.key, "pct")] = pct
        columns[(ind.key, "pct_n")] = n.astype(float)
        columns[(ind.key, "chg")] = _change(value, profile.change_lag)
        columns[(ind.key, "streak")] = _streak(value)
    columns[("_", "close")] = bars.close.iloc[:, 0].to_numpy(dtype=float)
    data = pd.DataFrame(columns, index=bars.close.index)
    data.columns = pd.MultiIndex.from_tuples(list(columns))
    return TrendFrame(profile=profile, data=data)


# ------------------------------------------------------------------ shared display rounding
# Labels' reasons, the brief and the LLM number whitelist all render numbers through these, so a
# number quoted in a reason is byte-identical to the one in the brief table.


def round_sig(x: float, sig: int = 3) -> float | None:
    """``x`` to ``sig`` significant digits; NaN -> None; infinities pass through, and a value that
    rounds past the largest double (``1.796e308``) becomes the infinity of its sign."""
    if x is None or math.isnan(x):
        return None
    if math.isinf(x) or x == 0:
        return float(x) + 0.0
    digits = sig - 1 - math.floor(math.log10(abs(x)))
    try:
        return round(float(x), digits) + 0.0
    except OverflowError:
        return math.copysign(math.inf, x)


def pct100(p: float) -> int | None:
    """A 0-1 percentile as an integer 0-100 (half up); NaN -> None."""
    if p is None or math.isnan(p):
        return None
    return math.floor(p * 100 + 0.5)


def num_str(v: float | None) -> str:
    """Positional rendering; None -> "—". Magnitudes below 1e-6 (or >= 1e16) use the exponent
    form (``1.75e-39``) so a tiny slope never prints a 40-character ``0.000…`` string."""
    if v is None:
        return "—"
    if isinstance(v, (int, np.integer)):
        return str(int(v))
    if math.isinf(v):
        return "inf" if v > 0 else "-inf"
    x = float(v)
    if x != 0 and not math.isnan(x) and not 1e-6 <= abs(x) < 1e16:
        return np.format_float_scientific(x, trim="-", exp_digits=1)
    return np.format_float_positional(x, trim="-")
