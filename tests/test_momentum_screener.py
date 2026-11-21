"""Tests for the momentum screener (slope × R²)."""

from unittest.mock import AsyncMock

import numpy as np
import pandas as pd
import pytest

from app.services.screening import MarketDataProvider
from app.services.screening.screeners.momentum import (
    MomentumParams,
    MomentumScreener,
    _slope_r2,
)
from app.services.screening.screeners.swing import SwingScreener
from app.services.screening.service import ScreeningService, ScreenJobSpec, ScreenResult


def _df(closes: list[float], n: int | None = None) -> pd.DataFrame:
    """Build an OHLCV DataFrame from a list of closes."""
    if n is not None:
        closes = closes[:n]
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="D")
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame(
        {"open": c, "high": c, "low": c, "close": c, "volume": 100.0}, index=idx
    )


# ────────────────────────────────────────────────────────────────────────────
# 4.1 Unit test slope×R² computation
# ────────────────────────────────────────────────────────────────────────────


class TestSlopeR2:
    def test_perfect_linear_uptrend(self):
        """A perfectly linear uptrend should have R²=1 and positive slope."""
        close = np.arange(100.0, 120.0)  # 20 bars, perfectly linear
        score = _slope_r2(close, window=20)
        assert score is not None
        assert score > 0
        # R² should be exactly 1 for perfect line → score = 10000 * slope * 1
        # slope on normalized prices: (119/100 - 100/100) / regression = positive
        assert score > 50  # substantial positive score

    def test_perfect_linear_downtrend(self):
        """A perfectly linear downtrend should have negative score."""
        close = np.arange(120.0, 100.0, -1.0)  # 20 bars, perfectly linear down
        score = _slope_r2(close, window=20)
        assert score is not None
        assert score < 0

    def test_flat_series(self):
        """A flat series should have ~0 slope, thus ~0 score."""
        close = np.full(20, 100.0)
        score = _slope_r2(close, window=20)
        # Flat → slope=0, ss_tot=0 → R²=0, score = 10000*0*0 = 0
        assert score is not None
        assert abs(score) < 0.01

    def test_noisy_series_lower_r2(self):
        """A noisy series should have lower score than a clean one, same drift."""
        rng = np.random.default_rng(42)
        clean = np.linspace(100, 110, 60)
        noisy = clean + rng.normal(0, 5, 60)
        score_clean = _slope_r2(clean, window=60)
        score_noisy = _slope_r2(noisy, window=60)
        assert score_clean is not None and score_noisy is not None
        # Clean series has higher R² → higher absolute score
        assert abs(score_clean) > abs(score_noisy)

    def test_insufficient_data_returns_none(self):
        """Not enough bars → None."""
        close = np.array([100.0, 101.0, 102.0])
        assert _slope_r2(close, window=20) is None

    def test_zero_base_returns_none(self):
        """If first price in window is 0 → cannot normalize → None."""
        close = np.zeros(20)
        assert _slope_r2(close, window=20) is None


# ────────────────────────────────────────────────────────────────────────────
# 4.2 Multi-period scoring and tier classification
# ────────────────────────────────────────────────────────────────────────────


class TestMultiPeriodAndTier:
    def test_rising_series_all_periods_positive(self):
        """A long rising series should have all periods positive → tier=10."""
        closes = list(range(100, 300))  # 200 bars, steady rise
        screener = MomentumScreener()
        hit = screener.evaluate(_df(closes), MomentumParams())
        assert hit is not None
        assert hit.snapshot["tier"] == 10
        assert hit.snapshot["momentum_20d"] > 0
        assert hit.snapshot["momentum_40d"] > 0
        assert hit.snapshot["momentum_60d"] > 0
        assert hit.snapshot["momentum_126d"] > 0

    def test_falling_series_all_periods_negative(self):
        """A long falling series should have all periods negative → tier=0."""
        closes = list(range(300, 100, -1))  # 200 bars, steady fall
        screener = MomentumScreener()
        hit = screener.evaluate(_df(closes), MomentumParams())
        assert hit is not None
        assert hit.snapshot["tier"] == 0
        assert hit.snapshot["momentum_20d"] < 0
        assert hit.snapshot["momentum_126d"] < 0

    def test_mixed_periods_partial_tier(self):
        """Short-term rise but long-term fall → partial tier."""
        # 126 bars falling then 60 bars rising → short periods positive, long negative
        closes = list(range(200, 74, -1)) + list(range(74, 134))
        assert len(closes) == 186
        screener = MomentumScreener()
        params = MomentumParams(periods=[20, 40, 60, 126], weights=[1, 2, 3, 4])
        hit = screener.evaluate(_df(closes), params)
        assert hit is not None
        # Short periods (20, 40, 60) see the recent rise → positive
        assert hit.snapshot["momentum_20d"] > 0
        # 126-day period sees net decline → negative
        assert hit.snapshot["momentum_126d"] < 0
        # tier should be between 0 and 10
        assert 0 < hit.snapshot["tier"] < 10

    def test_custom_periods_and_weights(self):
        """Custom periods produce correctly named snapshot keys."""
        closes = list(range(100, 260))  # 160 bars
        params = MomentumParams(periods=[10, 30, 50, 100], weights=[1, 1, 1, 1])
        screener = MomentumScreener()
        hit = screener.evaluate(_df(closes), params)
        assert hit is not None
        assert "momentum_10d" in hit.snapshot
        assert "momentum_30d" in hit.snapshot
        assert "momentum_50d" in hit.snapshot
        assert "momentum_100d" in hit.snapshot
        # Equal weights, all positive → tier = 4
        assert hit.snapshot["tier"] == 4

    def test_raw_score_is_weighted_sum(self):
        """The raw score should equal the weighted sum of period scores."""
        closes = list(range(100, 300))
        params = MomentumParams(periods=[20, 60], weights=[2, 3], abs_filter=False)
        screener = MomentumScreener()
        hit = screener.evaluate(_df(closes), params)
        assert hit is not None
        expected = 2 * hit.snapshot["momentum_20d"] + 3 * hit.snapshot["momentum_60d"]
        assert abs(hit.score - expected) < 0.01


# ────────────────────────────────────────────────────────────────────────────
# 4.3 Absolute momentum filter
# ────────────────────────────────────────────────────────────────────────────


class TestAbsoluteMomentum:
    def test_positive_return_strong_signal(self):
        """Rising series → signal = strong."""
        closes = list(range(100, 300))
        screener = MomentumScreener()
        hit = screener.evaluate(_df(closes), MomentumParams(abs_filter=True))
        assert hit is not None
        assert hit.snapshot["signal"] == "strong"
        assert hit.snapshot["return_126d"] > 10

    def test_negative_return_weak_signal(self):
        """Falling series → signal = weak."""
        closes = list(range(300, 100, -1))
        screener = MomentumScreener()
        hit = screener.evaluate(_df(closes), MomentumParams(abs_filter=True))
        assert hit is not None
        assert hit.snapshot["signal"] == "weak"
        assert hit.snapshot["return_126d"] < -10

    def test_filter_disabled(self):
        """When abs_filter=False, no signal or return key is emitted."""
        closes = list(range(300, 100, -1))
        screener = MomentumScreener()
        hit = screener.evaluate(_df(closes), MomentumParams(abs_filter=False))
        assert hit is not None
        assert "signal" not in hit.snapshot
        assert "return_126d" not in hit.snapshot

    def test_custom_abs_window(self):
        """Custom abs_window uses different lookback and dynamic return key."""
        # Last 20 bars fall but last 60 bars net positive
        closes = list(range(100, 200)) + list(range(200, 180, -1))
        screener = MomentumScreener()
        params_short = MomentumParams(
            periods=[20], weights=[1], abs_filter=True, abs_window=20
        )
        hit = screener.evaluate(_df(closes), params_short)
        assert hit is not None
        # Last 20 bars fell → bearish or weak signal
        assert hit.snapshot["signal"] in ("bearish", "weak")
        # Return key should reflect abs_window, not hardcoded 126
        assert "return_20d" in hit.snapshot
        assert "return_126d" not in hit.snapshot

    def test_bullish_signal(self):
        """Small positive return (0-10%) → bullish."""
        # Build a series that rises ~5% over last 126 bars
        base = [100.0] * 126
        base[-1] = 105.0  # 5% gain
        screener = MomentumScreener()
        params = MomentumParams(periods=[20], weights=[1], abs_filter=True, abs_window=126)
        hit = screener.evaluate(_df(base), params)
        assert hit is not None
        assert hit.snapshot["signal"] == "bullish"

    def test_bearish_signal(self):
        """Small negative return (-10% to 0%) → bearish."""
        base = [100.0] * 126
        base[-1] = 95.0  # -5% loss
        screener = MomentumScreener()
        params = MomentumParams(periods=[20], weights=[1], abs_filter=True, abs_window=126)
        hit = screener.evaluate(_df(base), params)
        assert hit is not None
        assert hit.snapshot["signal"] == "bearish"


# ────────────────────────────────────────────────────────────────────────────
# 4.4 Cross-sectional z-score normalization
# ────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("screener", "scores", "expected"),
    [
        # momentum declares cross_sectional: std == 0 collapses every score to 0.0
        (MomentumScreener(), [42.0], [0.0]),
        (MomentumScreener(), [5.0, 5.0, 5.0], [0.0, 0.0, 0.0]),
        # std > 0: sorted descending, population (ddof=0) z-score
        (MomentumScreener(), [10.0, 30.0], [1.0, -1.0]),
        # swing declares it off: raw scores pass through untouched
        (SwingScreener(), [3.0, 1.0, 2.0], [3.0, 1.0, 2.0]),
    ],
    ids=["single", "identical", "spread", "not_cross_sectional"],
)
def test_normalize_uses_the_screener_declaration(screener, scores, expected):
    results = [
        ScreenResult(code=f"C{i}", name=f"C{i}", score=s, snapshot={"i": i})
        for i, s in enumerate(scores)
    ]
    out = ScreeningService()._normalize(screener, results)
    assert [r.score for r in out] == expected
    if screener.cross_sectional:
        assert [r.snapshot["raw_score"] for r in out] == sorted(scores, reverse=True)
    else:
        assert out == results


# ────────────────────────────────────────────────────────────────────────────
# 4.5 Frequency restriction
# ────────────────────────────────────────────────────────────────────────────


class TestFrequencyRestriction:
    @pytest.mark.anyio
    async def test_non_daily_frequency_raises(self):
        """Requesting a non-daily frequency for momentum is a per-job error."""
        svc = ScreeningService()
        session = AsyncMock()
        outcomes = await svc.run_batch(
            session=session,
            user_id=1,
            group_ids=[],
            jobs=[ScreenJobSpec("momentum", "60m", {})],
            codes=["FAKE"],
        )
        assert outcomes[0].run is None
        assert "only supports frequencies" in outcomes[0].error


# ────────────────────────────────────────────────────────────────────────────
# 4.6 min_bars calculation
# ────────────────────────────────────────────────────────────────────────────


class TestMinBars:
    @pytest.mark.parametrize(
        ("periods", "abs_filter", "abs_window", "expected"),
        [
            ([20, 40, 60, 126], False, 126, 126),  # filter off: max(periods)
            ([20, 40], True, 200, 200),  # abs_window exceeds max(periods)
            ([20, 40, 60, 200], True, 126, 200),  # max(periods) exceeds abs_window
        ],
    )
    def test_required_bars(self, periods, abs_filter, abs_window, expected):
        params = MomentumParams(
            periods=periods,
            weights=list(range(1, len(periods) + 1)),
            abs_filter=abs_filter,
            abs_window=abs_window,
        )
        assert MomentumScreener().required_bars(params) == expected

    def test_insufficient_bars_returns_none(self):
        """Instrument with fewer bars than required should not produce a hit."""
        screener = MomentumScreener()
        params = MomentumParams(periods=[20, 40, 60, 126], weights=[1, 2, 3, 4])
        short_df = _df(list(range(100, 120)))  # only 20 bars
        hit = screener.evaluate(short_df, params)
        assert hit is None


# ────────────────────────────────────────────────────────────────────────────
# 4.7 Integration: end-to-end via service
# ────────────────────────────────────────────────────────────────────────────


class TestMomentumIntegration:
    @pytest.mark.anyio
    async def test_run_with_multiple_codes(self):
        """Full run with multiple codes should produce z-score normalized results."""
        rising = list(range(100, 300))
        falling = list(range(300, 100, -1))
        flat = [150.0] * 200

        def fake_fetch(codes, *, freq, start, adjust, source, market=None):
            data = {"RISE": rising, "FALL": falling, "FLAT": flat}
            return {c: _df(data[c]) for c in codes if c in data}

        provider = MarketDataProvider(fetch=fake_fetch)
        svc = ScreeningService(provider=provider)
        session = AsyncMock()
        outcomes = await svc.run_batch(
            session=session,
            user_id=1,
            group_ids=[],
            jobs=[ScreenJobSpec("momentum", "1d", {})],
            codes=["RISE", "FALL", "FLAT"],
        )
        result = outcomes[0].run

        assert result.screener == "momentum"
        assert result.evaluated == 3
        assert len(result.results) == 3

        # Results should be sorted by z-score descending
        scores = [r.score for r in result.results]
        assert scores == sorted(scores, reverse=True)

        # Rising should be top, falling should be bottom
        assert result.results[0].code == "RISE"
        assert result.results[-1].code == "FALL"

        # Each result should have raw_score and tier in snapshot
        for r in result.results:
            assert "raw_score" in r.snapshot
            assert "tier" in r.snapshot
            assert "signal" in r.snapshot

        # Rising → strong, falling → weak
        rise_result = next(r for r in result.results if r.code == "RISE")
        fall_result = next(r for r in result.results if r.code == "FALL")
        assert rise_result.snapshot["signal"] == "strong"
        assert fall_result.snapshot["signal"] == "weak"


# ────────────────────────────────────────────────────────────────────────────
# Params validation
# ────────────────────────────────────────────────────────────────────────────


class TestMomentumParams:
    def test_mismatched_periods_weights_rejected(self):
        """periods and weights of different length should fail validation."""
        with pytest.raises(ValueError, match="same length"):
            MomentumParams(periods=[20, 40, 60], weights=[1, 2])
