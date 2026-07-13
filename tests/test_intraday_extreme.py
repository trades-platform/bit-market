"""Tests for the pure intraday new-high / new-low detector."""

from __future__ import annotations

from datetime import time

import numpy as np
import pandas as pd

from app.services.analysis.intraday_extreme import (
    DEFAULT_SESSION_START,
    IntradayExtreme,
    SessionExtreme,
)


def _frame_1m(
    highs: list[float],
    lows: list[float],
    *,
    start: str = "09:30",
    day: str = "2026-07-09",
) -> pd.DataFrame:
    """Build a ``1m`` OHLC frame of ``len(highs)`` bars from ``start`` on ``day``.

    ``close`` sits midway between each bar's high and low; ``open`` mirrors it.
    The index is a naive local ``1min`` DatetimeIndex (the basis the detector
    compares against ``session_start``).
    """
    n = len(highs)
    idx = pd.date_range(f"{day} {start}", periods=n, freq="1min")
    highs_a = np.asarray(highs, dtype=float)
    lows_a = np.asarray(lows, dtype=float)
    mid = (highs_a + lows_a) / 2.0
    return pd.DataFrame(
        {"open": mid, "high": highs_a, "low": lows_a, "close": mid}, index=idx
    )


def test_seed_excludes_pre_1000_bars():
    # 09:30 → 10:04: the pre-10:00 bars carry the day's spike (high 200, low 1),
    # but only the >=10:00 bars (indices 30..34) should feed the baseline.
    highs = [200.0] * 30 + [110.0, 111.0, 112.0, 113.0, 114.0]
    lows = [1.0] * 30 + [100.0, 101.0, 99.0, 102.0, 103.0]
    frame = _frame_1m(highs, lows)
    se = SessionExtreme()
    se.seed(frame)
    assert se.seeded
    assert se.high == 114.0  # max of the >=10:00 highs, not the 200 spike
    assert se.low == 99.0  # min of the >=10:00 lows, not the 1 flush
    assert se.session_start == DEFAULT_SESSION_START


def test_tick_above_high_emits_new_high_and_raises_high():
    frame = _frame_1m([110.0, 111.0], [100.0, 101.0], start="10:00")
    se = SessionExtreme()
    se.seed(frame)
    assert se.high == 111.0
    ts = pd.Timestamp("2026-07-09 10:05")
    verdict = se.update(111.5, ts)
    assert isinstance(verdict, IntradayExtreme)
    assert verdict.side == "new_high"
    assert verdict.price == 111.5
    assert verdict.session_high == 111.5
    assert se.high == 111.5  # running high raised


def test_tick_below_low_emits_new_low_and_lowers_low():
    frame = _frame_1m([110.0, 111.0], [100.0, 101.0], start="10:00")
    se = SessionExtreme()
    se.seed(frame)
    assert se.low == 100.0
    ts = pd.Timestamp("2026-07-09 10:05")
    verdict = se.update(99.5, ts)
    assert isinstance(verdict, IntradayExtreme)
    assert verdict.side == "new_low"
    assert verdict.price == 99.5
    assert verdict.session_low == 99.5
    assert se.low == 99.5  # running low lowered


def test_tick_inside_range_emits_nothing():
    frame = _frame_1m([110.0], [100.0], start="10:00")
    se = SessionExtreme()
    se.seed(frame)
    ts = pd.Timestamp("2026-07-09 10:05")
    assert se.update(105.0, ts) is None
    # Touching the extreme (not strictly beyond) also does nothing.
    assert se.update(110.0, ts) is None
    assert se.update(100.0, ts) is None
    assert se.high == 110.0
    assert se.low == 100.0


def test_empty_seed_first_tick_initialises_without_verdict():
    # All bars are before 10:00 → no qualifying bar → empty baseline.
    frame = _frame_1m([200.0] * 20, [1.0] * 20, start="09:30")
    se = SessionExtreme()
    se.seed(frame)
    assert not se.seeded
    # Pre-session ticks are ignored entirely: they neither seed the baseline nor
    # fire, so the opening range can't trigger new highs/lows before 10:00.
    assert se.update(50.0, pd.Timestamp("2026-07-09 09:45")) is None
    assert not se.seeded
    assert se.update(9999.0, pd.Timestamp("2026-07-09 09:59")) is None
    assert not se.seeded
    # The first in-session tick initialises the baseline silently (no prior
    # extreme to break).
    ts = pd.Timestamp("2026-07-09 10:05")
    assert se.update(50.0, ts) is None
    assert se.seeded
    assert se.high == 50.0
    assert se.low == 50.0
    # Now a genuinely new extreme fires.
    verdict = se.update(60.0, ts)
    assert verdict is not None
    assert verdict.side == "new_high"


def test_no_high_low_columns_leaves_baseline_empty():
    idx = pd.date_range("2026-07-09 10:00", periods=3, freq="1min")
    frame = pd.DataFrame({"close": [100.0, 101.0, 102.0]}, index=idx)
    se = SessionExtreme()
    se.seed(frame)
    assert not se.seeded


def test_session_start_knob_changes_seed_window():
    # 10:00 → 10:04. With a 10:03 cut-off only the last two bars seed the base.
    frame = _frame_1m(
        [110.0, 120.0, 130.0, 111.0, 112.0],
        [100.0, 90.0, 80.0, 101.0, 102.0],
        start="10:00",
    )
    se = SessionExtreme(session_start=time(10, 3))
    se.seed(frame)
    assert se.high == 112.0  # bars 3..4 only (10:03, 10:04)
    assert se.low == 101.0
    # Re-seeding with an explicit override widens the window to include the spike.
    se.seed(frame, session_start=time(10, 0))
    assert se.session_start == time(10, 0)
    assert se.high == 130.0
    assert se.low == 80.0
