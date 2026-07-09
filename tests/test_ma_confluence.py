"""Tests for the pure MA20/MA60 trend-continuation pullback detector.

Synthetic frames set up a steep trend (to warm the MA slopes past the angle
gate) with a final bar that snaps price back to within ``band`` of MA20 — the
pullback touch that arms the signal. Gates are exercised by tightening the knobs
on the same frame and by starving history.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.services.analysis.ma_confluence import (
    DEFAULT_BAND,
    DEFAULT_THETA,
    DEFAULT_TOUCH_TOL,
    compute_ma_confluence,
)
from app.services.analysis.scoring import MA_SHORT

# --- helpers ---------------------------------------------------------------


def _frame(closes: np.ndarray) -> pd.DataFrame:
    idx = pd.date_range("2020-01-01", periods=len(closes), freq="D")
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame(
        {"open": c, "high": c + 1.0, "low": c - 1.0, "close": c, "volume": 1000.0},
        index=idx,
    )


def _sell_setup(n: int = 140, delta: float = 0.003) -> pd.DataFrame:
    """Steep downtrend (death cross, both angles < 0) ending in a bounce up to
    ``delta`` below MA20 — a resistance-test sell."""
    ramp = np.linspace(100.0, 40.0, n)
    k = (1 - delta) / MA_SHORT
    last = k * ramp[-(MA_SHORT - 1):].sum() / (1 - k)
    return _frame(np.append(ramp, last))


def _buy_setup(n: int = 140, delta: float = 0.003) -> pd.DataFrame:
    """Steep uptrend (golden cross, both angles > 0) ending in a pullback down to
    ``delta`` above MA20 — a support-test buy."""
    ramp = np.linspace(40.0, 100.0, n)
    k = (1 + delta) / MA_SHORT
    last = k * ramp[-(MA_SHORT - 1):].sum() / (1 - k)
    return _frame(np.append(ramp, last))


# --- signal detection ------------------------------------------------------


def test_sell_setup_detected():
    sig = compute_ma_confluence(_sell_setup())
    assert sig is not None
    assert sig.side == "sell"
    assert sig.touched == "ma20"
    assert sig.ma20 < sig.ma60  # death cross
    assert sig.angle20 <= -DEFAULT_THETA
    assert sig.angle60 <= -DEFAULT_THETA
    assert abs(sig.dist20) <= DEFAULT_BAND
    assert not sig.insufficient_history


def test_buy_setup_detected():
    sig = compute_ma_confluence(_buy_setup())
    assert sig is not None
    assert sig.side == "buy"
    assert sig.touched == "ma20"
    assert sig.ma20 > sig.ma60  # golden cross
    assert sig.angle20 >= DEFAULT_THETA
    assert sig.angle60 >= DEFAULT_THETA
    assert abs(sig.dist20) <= DEFAULT_BAND
    assert not sig.insufficient_history


def test_no_signal_when_angle_not_steep_enough():
    # Price is right at MA20 (a real touch), but demanding a far steeper slope
    # than the trend provides fails the angle gate → no setup.
    sig = compute_ma_confluence(_sell_setup(), theta=100.0)
    assert sig is not None
    assert sig.side is None
    assert sig.touched is None


def test_insufficient_history_flagged():
    sig = compute_ma_confluence(_frame(np.linspace(100.0, 90.0, 30)))
    assert sig is not None
    assert sig.side is None
    assert sig.insufficient_history is True


def test_band_knob_changes_outcome():
    frame = _sell_setup()  # touch sits ~0.3% from MA20
    assert compute_ma_confluence(frame).side == "sell"
    # A far tighter band no longer counts the 0.3% touch as "near" → no setup.
    assert compute_ma_confluence(frame, band=0.01).side is None


def test_theta_knob_changes_outcome():
    frame = _sell_setup()
    assert compute_ma_confluence(frame).side == "sell"
    assert compute_ma_confluence(frame, theta=100.0).side is None


def test_no_signal_when_price_floats_above_ma_without_touching():
    # Uptrend pullback that closes within ``band`` of MA20 but whose bar's low
    # stays ~0.3% above MA20 — further than the ``touch_tol`` wick tolerance. This
    # is the false "touch" that made 513010 fire a spurious buy: a close near the
    # MA is not enough; the approaching wick must reach within tolerance.
    frame = _buy_setup()
    last = frame.index[-1]
    close = float(frame.at[last, "close"])
    frame.at[last, "high"] = close + 0.02
    frame.at[last, "low"] = close - 0.02  # tiny range, stays ~0.3% above MA20
    sig = compute_ma_confluence(frame)
    assert sig is not None
    assert abs(sig.dist20) <= DEFAULT_BAND  # still "near" by close distance
    assert sig.side is None  # but wick never neared MA → no signal


def test_touch_counts_when_wick_nears_ma_without_piercing():
    # A pullback whose low comes within ``touch_tol`` of MA20 but never trades at
    # or below it still counts: the wick need not pierce the MA, only reach near
    # it. delta=0.001 lands the bar ~0.1% above MA20 (inside the 0.15% default
    # tolerance); flattening the bar to a doji keeps its low there too.
    frame = _buy_setup(delta=0.001)
    last = frame.index[-1]
    close = float(frame.at[last, "close"])
    frame.at[last, "high"] = close
    frame.at[last, "low"] = close  # low sits ~0.1% ABOVE MA20, never piercing it
    sig = compute_ma_confluence(frame)
    assert sig is not None
    assert sig.side == "buy"
    assert sig.touched == "ma20"
    assert 0.0 < sig.dist20 <= DEFAULT_TOUCH_TOL  # above the MA, within tolerance


def test_none_frame_returns_none():
    assert compute_ma_confluence(None) is None
