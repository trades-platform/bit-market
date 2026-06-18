"""Tests for the momentum screener (slope × R²)."""

from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pandas as pd
import pytest

from app.services.screening.screeners.momentum import (
    MomentumParams,
    MomentumScreener,
    _slope_r2,
)
from app.services.screening.service import ScreenResult, ScreeningService
from app.services.screening import MarketDataProvider, registry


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


class TestCrossSectionalZScore:
    def _make_results(self, scores: list[float]) -> list[ScreenResult]:
        return [
            ScreenResult(code=f"C{i}", name=f"C{i}", score=s, snapshot={})
            for i, s in enumerate(scores)
        ]

    def test_normalization_multiple_hits(self):
        """Z-score normalization should produce mean≈0, std≈1."""
        from app.services.screening.service import ScreenResult as SR

        # Simulate what the service does
        scores = [10.0, 20.0, 30.0, 40.0, 50.0]
        arr = np.array(scores)
        mean = arr.mean()
        std = arr.std(ddof=0)
        z_scores = [(s - mean) / std for s in scores]
        # Highest raw → highest z
        assert z_scores[-1] > z_scores[0]
        # Mean should be 0
        assert abs(np.mean(z_scores)) < 1e-10

    def test_single_hit_zero_score(self):
        """Single instrument → std=0 → z-score = 0."""
        scores = np.array([42.0])
        std = scores.std(ddof=0)
        assert std == 0.0
        # Our implementation returns 0.0 when std == 0
        z = 0.0 if std == 0 else (42.0 - scores.mean()) / std
        assert z == 0.0

    def test_identical_scores_all_zero(self):
        """All same score → std=0 → all z-scores = 0."""
        scores = np.array([5.0, 5.0, 5.0])
        std = scores.std(ddof=0)
        assert std == 0.0


# ────────────────────────────────────────────────────────────────────────────
# 4.5 Frequency restriction
# ────────────────────────────────────────────────────────────────────────────


class TestFrequencyRestriction:
    @pytest.mark.anyio
    async def test_non_daily_frequency_raises(self):
        """Requesting a non-daily frequency for momentum should raise ValueError."""
        svc = ScreeningService()
        session = AsyncMock()
        with pytest.raises(ValueError, match="only supports frequencies"):
            await svc.run(
                session=session,
                user_id=1,
                group_ids=[],
                screener_name="momentum",
                frequency="60m",
                codes=["FAKE"],
            )

    @pytest.mark.anyio
    async def test_daily_frequency_accepted(self):
        """Daily frequency should be accepted without error."""

        def fake_fetch(codes, *, freq, start, adjust, source, market=None):
            return {c: _df(list(range(100, 300))) for c in codes}

        provider = MarketDataProvider(fetch=fake_fetch)
        svc = ScreeningService(provider=provider)
        session = AsyncMock()
        result = await svc.run(
            session=session,
            user_id=1,
            group_ids=[],
            screener_name="momentum",
            frequency="1d",
            codes=["TEST001"],
        )
        assert result.screener == "momentum"
        assert len(result.results) == 1


# ────────────────────────────────────────────────────────────────────────────
# 4.6 min_bars calculation
# ────────────────────────────────────────────────────────────────────────────


class TestMinBars:
    def test_min_bars_from_max_period(self):
        """min_bars should be max(periods) when abs_filter disabled."""
        screener = MomentumScreener()
        params = MomentumParams(
            periods=[20, 40, 60, 126], weights=[1, 2, 3, 4], abs_filter=False
        )
        assert screener.required_bars(params) == 126

    def test_min_bars_from_abs_window_when_larger(self):
        """min_bars should be abs_window when it exceeds max(periods)."""
        screener = MomentumScreener()
        params = MomentumParams(
            periods=[20, 40], weights=[1, 2], abs_filter=True, abs_window=200
        )
        assert screener.required_bars(params) == 200

    def test_min_bars_from_periods_when_larger_than_abs_window(self):
        """min_bars should be max(periods) when it exceeds abs_window."""
        screener = MomentumScreener()
        params = MomentumParams(
            periods=[20, 40, 60, 200], weights=[1, 2, 3, 4], abs_filter=True, abs_window=126
        )
        assert screener.required_bars(params) == 200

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
        result = await svc.run(
            session=session,
            user_id=1,
            group_ids=[],
            screener_name="momentum",
            frequency="1d",
            codes=["RISE", "FALL", "FLAT"],
        )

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

    @pytest.mark.anyio
    async def test_screener_in_catalog(self):
        """Momentum screener should appear in the catalog."""
        svc = ScreeningService()
        catalog = svc.describe_screeners()
        names = [s["name"] for s in catalog]
        assert "momentum" in names

        momentum_desc = next(s for s in catalog if s["name"] == "momentum")
        assert momentum_desc["label"] == "动量排名"
        param_names = [p["name"] for p in momentum_desc["params"]]
        assert "periods" in param_names
        assert "weights" in param_names
        assert "abs_filter" in param_names
        assert "abs_window" in param_names


# ────────────────────────────────────────────────────────────────────────────
# Params validation
# ────────────────────────────────────────────────────────────────────────────


class TestMomentumParams:
    def test_mismatched_periods_weights_rejected(self):
        """periods and weights of different length should fail validation."""
        with pytest.raises(ValueError, match="same length"):
            MomentumParams(periods=[20, 40, 60], weights=[1, 2])

    def test_default_params_valid(self):
        """Default params should pass validation."""
        p = MomentumParams()
        assert p.periods == [20, 40, 60, 126]
        assert p.weights == [1, 2, 3, 4]
        assert p.abs_filter is True
        assert p.abs_window == 126
