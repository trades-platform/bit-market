"""compute(): identity with the momentum scorers, prefix invariance, rolling percentile (§6.1-6.3)."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from app.services.strategy.momentum.errors import ConfigurationError
from app.services.strategy.momentum.scorers import get_scorer
from app.services.trend_insight import (
    Subject,
    bars_from_kline,
    compute,
    label,
    make_brief,
    resolve_profile,
    rolling_percentile,
)
from app.services.trend_insight.frame import _streak
from tests.services.trend_insight.helpers import kline, load_bars

PROFILE = resolve_profile("default")


@pytest.fixture(scope="module")
def bars():
    return bars_from_kline(load_bars())


@pytest.fixture(scope="module")
def frame(bars):
    return compute(bars, PROFILE)


def test_values_are_the_momentum_scorers(bars, frame):
    for ind in PROFILE.indicators:
        direct = get_scorer(ind.scorer)(bars, ind.n, ind.params).iloc[:, 0].to_numpy()
        assert np.array_equal(frame.column(ind.key, "value"), direct, equal_nan=True), ind.key


def test_overflowing_slope_keeps_inf():
    closes = np.concatenate([np.full(30, 10.0), 10.0 * np.exp(np.arange(1, 41) * 3.0)])
    frame = compute(bars_from_kline(kline(closes)), PROFILE)
    value = frame.column("slope20", "value")
    assert np.isposinf(value[-1])
    assert math.isnan(frame.column("slope20", "chg")[-1])      # inf - x is not a change
    assert frame.column("slope20", "streak")[-1] >= 1           # +inf counts as positive


def test_prefix_invariance(bars, frame):
    for k in (1, 25, 61, 200, 321, len(bars.close) - 7):
        sub = bars_from_kline(load_bars().iloc[:k])
        pd.testing.assert_frame_equal(compute(sub, PROFILE).data, frame.data.iloc[:k], check_exact=True)


def test_label_and_brief_read_no_future(frame):
    data = load_bars()
    for i in (59, 150, 300, len(frame) - 30):
        cut = compute(bars_from_kline(data.iloc[:i + 1]), PROFILE)
        assert label(frame, at=i) == label(cut, -1)
        s = Subject("x")
        assert make_brief(frame, label(frame, i), subject=s, at=i) == make_brief(cut, label(cut), subject=s)


def test_short_history_gives_nan_not_errors():
    frame = compute(bars_from_kline(kline(np.linspace(10, 11, 30))), PROFILE)
    assert np.isnan(frame.column("slope60", "value")).all()
    assert np.isnan(frame.column("slope20", "pct")).all()
    assert not np.isnan(frame.column("slope20", "value")[-1])


def test_rejects_multi_column_bars(bars):
    from app.services.strategy.momentum.bars import Bars

    two = Bars(*(pd.concat([t, t.rename(columns={"x": "y"})], axis=1)
                 for t in (bars.open, bars.high, bars.low, bars.close)))
    with pytest.raises(ConfigurationError):
        compute(two, PROFILE)


def test_change_and_streak_columns(frame):
    v = frame.column("slope20", "value")
    chg = frame.column("slope20", "chg")
    lag = PROFILE.change_lag
    i = len(v) - 1
    assert chg[i] == pytest.approx(v[i] - v[i - lag])
    s = _streak(np.array([np.nan, 1.0, 2.0, 0.0, -1.0, np.nan, 3.0, 4.0]))
    assert np.isnan(s[0]) and np.isnan(s[5])
    assert list(s[[1, 2, 3, 4, 6, 7]]) == [1, 2, 1, 2, 1, 2]     # zero sides with <= 0


# ------------------------------------------------------------------ rolling_percentile


def _naive(x, window, min_periods):
    pct, cnt = [], []
    for t in range(len(x)):
        win = [v for v in x[max(0, t - window + 1):t + 1] if not math.isnan(v)]
        cnt.append(len(win))
        if math.isnan(x[t]) or len(win) < min_periods:
            pct.append(math.nan)
            continue
        less = sum(v < x[t] for v in win)
        eq = sum(v == x[t] for v in win)
        pct.append((less + 0.5 * eq) / len(win))
    return np.array(pct), np.array(cnt)


@pytest.mark.parametrize("window,min_periods", [(5, 1), (5, 3), (7, 7), (50, 10)])
def test_rolling_percentile_matches_naive(window, min_periods):
    rng = np.random.default_rng(3)
    x = rng.integers(0, 6, 80).astype(float)              # many ties
    x[[0, 4, 5, 30, 31, 32]] = np.nan
    x[[10, 50]] = np.inf
    x[60] = -np.inf
    pct, n = rolling_percentile(x, window, min_periods)
    exp_pct, exp_n = _naive(x, window, min_periods)
    assert np.allclose(pct, exp_pct, equal_nan=True, rtol=0, atol=1e-15)
    assert np.array_equal(n, exp_n)


def test_rolling_percentile_edges():
    pct, n = rolling_percentile([1.0, 2.0, 3.0], 3, 3)
    assert np.isnan(pct[:2]).all() and pct[2] == pytest.approx(5 / 6)
    assert list(n) == [1, 2, 3]
    pct, _ = rolling_percentile([np.inf, 1.0, np.inf], 3, 1)
    assert pct[2] == pytest.approx((1 + 0.5 * 2) / 3)        # inf ranks highest, ties split
    pct, n = rolling_percentile([], 5, 1)
    assert pct.size == 0 and n.size == 0


def test_round_sig_overflow_becomes_infinity():
    import math

    from app.services.trend_insight.frame import round_sig

    assert round_sig(1.796e308) == math.inf and round_sig(-1.7976931348623157e308) == -math.inf
    assert round_sig(1.794e308) == 1.79e308
