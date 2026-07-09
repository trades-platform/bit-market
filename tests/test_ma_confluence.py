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
from app.services.analysis.scoring import MA_LONG, MA_SHORT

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


def _buy_ma60_touch() -> pd.DataFrame:
    """Long uptrend (MA60 steeply up, golden cross) with a short, sharp end flush
    that turns MA20 **down** and drops the final bar's low onto MA60 — a deep
    pullback that tests the *long* MA while the short MA has already rolled over.
    """
    closes = np.append(np.linspace(40.0, 100.0, 150), np.linspace(100.0, 88.0, 6)[1:])
    m60 = float(closes[-MA_LONG:].mean())  # SMA60 == rolling mean of last 60
    frame = _frame(closes)
    last = frame.index[-1]
    frame.at[last, "low"] = m60 * 1.001  # low grazes MA60 (inside touch_tol)
    frame.at[last, "close"] = m60 * 1.003  # close inside band, above MA60
    frame.at[last, "high"] = float(frame.at[last, "close"]) + 0.2
    return frame


def test_buy_ma60_touch_ignores_ma20_direction():
    # A pullback that grazes MA60 while MA20 has already turned down still fires a
    # buy: the MA60-touch gate only asks MA60 itself to slope steeply up.
    sig = compute_ma_confluence(_buy_ma60_touch())
    assert sig is not None
    assert sig.side == "buy"
    assert sig.touched == "ma60"
    assert sig.angle20 < 0  # short MA points the *other* way — no longer required
    assert sig.angle60 > 0  # long MA need only slope up (no theta gate)
    assert sig.ma20 > sig.ma60  # golden-cross regime


def test_buy_ma60_touch_needs_only_positive_angle():
    # The MA60 touch does not gate on ``theta`` (the MA20 steepness knob) — a
    # MA60 slope above its own ``ma60_min_angle`` floor is enough, even when
    # theta is set absurdly high (which would kill a MA20 touch).
    sig = compute_ma_confluence(_buy_ma60_touch(), theta=100.0)
    assert sig is not None
    assert sig.side == "buy"
    assert sig.touched == "ma60"
    assert 0 < sig.angle60 < 100.0  # shallow-vs-theta, yet still fires


def test_buy_ma60_touch_respects_min_angle_gate():
    # The separate ``ma60_min_angle`` floor suppresses a MA60 touch whose slope,
    # while positive, is shallower than the configured minimum.
    sig = compute_ma_confluence(_buy_ma60_touch(), ma60_min_angle=100.0)
    assert sig is not None
    assert sig.side is None
    assert sig.touched is None
    assert sig.ma60_min_angle == 100.0  # the knob is echoed back on the snapshot


def test_no_ma60_sell_emitted():
    # MA60 is buy-only: a bounce that grazes a *falling* MA60 must not fire a
    # sell (the short side is MA20-only). Mirror of ``_buy_ma60_touch``.
    closes = np.append(
        np.linspace(100.0, 40.0, 150), np.linspace(40.0, 52.0, 6)[1:]
    )
    m60 = float(closes[-MA_LONG:].mean())
    frame = _frame(closes)
    last = frame.index[-1]
    frame.at[last, "high"] = m60 * 0.999  # high grazes MA60 from below
    frame.at[last, "close"] = m60 * 0.997  # close inside band, below MA60
    frame.at[last, "low"] = float(frame.at[last, "close"]) - 0.2
    sig = compute_ma_confluence(frame)
    assert sig is not None
    assert not (sig.side == "sell" and sig.touched == "ma60")


def test_none_frame_returns_none():
    assert compute_ma_confluence(None) is None
