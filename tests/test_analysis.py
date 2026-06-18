import pandas as pd
import pytest

from app.services.analysis import blend, classify, ma_angles
from app.services.analysis.scoring import MIN_BARS, WEIGHT_DAILY, WEIGHT_INTRADAY
from app.services.screening.screener import is_multi_frequency
from app.services.screening.screeners.trend_quadrant import (
    TrendQuadrantParams,
    TrendQuadrantScreener,
)


def _df(closes: list[float]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="D")
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 100.0}, index=idx)


_RISING = list(range(1, 330))
_FALLING = list(range(330, 1, -1))


# --- Scoring helpers (retained; shared with the AI-insight tools) --------


def test_blend_uses_fixed_weights():
    assert blend(10.0, 20.0) == pytest.approx(WEIGHT_INTRADAY * 10.0 + WEIGHT_DAILY * 20.0)
    assert WEIGHT_INTRADAY == 0.3
    assert WEIGHT_DAILY == 0.7


def test_ma_angles_rising_is_positive():
    angles = ma_angles(_df(_RISING))
    assert angles is not None
    short, long = angles
    assert short > 0 and long > 0


def test_ma_angles_falling_is_negative():
    angles = ma_angles(_df(_FALLING))
    assert angles is not None
    short, long = angles
    assert short < 0 and long < 0


def test_classify_quadrants():
    assert classify(1.0, 1.0) == 1
    assert classify(1.0, -1.0) == 2
    assert classify(-1.0, 1.0) == 3
    assert classify(-1.0, -1.0) == 4


def test_classify_zero_counts_as_non_positive():
    # 0 is treated as "<= 0" on both axes.
    assert classify(0.0, 5.0) == 3
    assert classify(5.0, 0.0) == 2
    assert classify(0.0, 0.0) == 4


def test_ma_angles_insufficient_history_returns_none():
    assert ma_angles(_df(list(range(1, MIN_BARS)))) is None


# --- trend_quadrant screener (migrated from the analysis service) --------


def test_trend_quadrant_is_multi_frequency():
    screener = TrendQuadrantScreener()
    assert is_multi_frequency(screener)
    assert screener.frequencies == ("2h", "1d")


def test_trend_quadrant_reproduces_blend_and_quadrant():
    screener = TrendQuadrantScreener()
    hit = screener.evaluate_multi({"2h": _df(_RISING), "1d": _df(_RISING)}, TrendQuadrantParams())
    assert hit is not None
    # The screener must reproduce the scoring helpers on the same fixtures.
    intraday = ma_angles(_df(_RISING))
    daily = ma_angles(_df(_RISING))
    assert intraday is not None and daily is not None
    short = blend(intraday[0], daily[0])
    long = blend(intraday[1], daily[1])
    assert hit.score == pytest.approx(round(long, 4))
    assert hit.snapshot["short"] == pytest.approx(round(short, 4))
    assert hit.snapshot["long"] == pytest.approx(round(long, 4))
    assert hit.snapshot["quadrant"] == classify(short, long) == 1  # rising -> Q1
    assert set(hit.snapshot["intraday"]) == {"ma20", "ma60"}
    assert set(hit.snapshot["daily"]) == {"ma20", "ma60"}


def test_trend_quadrant_falling_is_quadrant_four():
    screener = TrendQuadrantScreener()
    hit = screener.evaluate_multi({"2h": _df(_FALLING), "1d": _df(_FALLING)}, TrendQuadrantParams())
    assert hit is not None
    assert hit.snapshot["quadrant"] == 4
    assert hit.snapshot["short"] < 0 and hit.snapshot["long"] < 0


def test_trend_quadrant_skips_insufficient_history():
    screener = TrendQuadrantScreener()
    # One frequency lacks enough warm-up bars -> no hit.
    frames = {"2h": _df(list(range(1, MIN_BARS))), "1d": _df(_RISING)}
    assert screener.evaluate_multi(frames, TrendQuadrantParams()) is None


def test_trend_quadrant_missing_frequency_returns_none():
    screener = TrendQuadrantScreener()
    assert screener.evaluate_multi({"1d": _df(_RISING)}, TrendQuadrantParams()) is None
