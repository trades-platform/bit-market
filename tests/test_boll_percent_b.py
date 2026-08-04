import pandas as pd
import pytest
from core_ti.schema import resolve_output_names

from app.services.indicators import get_engine
from app.services.screening import ScreeningService
from app.services.screening.screeners.boll_percent_b import (
    BollPercentBParams,
    BollPercentBScreener,
)


def _df(closes: list[float]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="D")
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 100.0}, index=idx)


# A gently rising series longer than the shared MIN_BARS warm-up threshold.
_RISING = [100.0 + i * 0.1 for i in range(300)]


def _expected_percent_b(df: pd.DataFrame, period: int = 20, std: float = 2.0) -> float:
    """Independently compute the latest-bar %B for cross-checking the screener."""
    frame = df.copy()
    engine = get_engine()
    engine.bb(frame, period=period, std=std)
    upper_col, _mid, lower_col = resolve_output_names(
        engine.get_indicator("bb").outputs, {"period": period, "std": std}
    )
    upper = float(frame[upper_col].iloc[-1])
    lower = float(frame[lower_col].iloc[-1])
    close = float(frame["close"].iloc[-1])
    return (close - lower) / (upper - lower)


def test_percent_b_scores_and_snapshot():
    df = _df(_RISING)
    hit = BollPercentBScreener().evaluate(df, BollPercentBParams())
    assert hit is not None

    expected = _expected_percent_b(df)
    assert hit.score == pytest.approx(expected, abs=1e-9)
    assert hit.snapshot["percent_b"] == round(expected, 4)
    assert set(hit.snapshot) >= {
        "close",
        "percent_b",
        "upper",
        "mid",
        "lower",
        "period",
        "std",
    }
    assert hit.snapshot["period"] == 20
    assert hit.snapshot["std"] == 2.0
    # Bands bracket the close: lower <= close <= upper for this in-band series.
    assert hit.snapshot["lower"] <= hit.snapshot["close"] <= hit.snapshot["upper"]


def test_unbounded_lists_instrument():
    # With no bounds every instrument with enough history is returned.
    hit = BollPercentBScreener().evaluate(_df(_RISING), BollPercentBParams())
    assert hit is not None


def test_min_value_filters():
    df = _df(_RISING)
    pb = BollPercentBScreener().evaluate(df, BollPercentBParams()).score
    # A lower bound above the actual %B excludes the instrument...
    assert BollPercentBScreener().evaluate(df, BollPercentBParams(min_value=pb + 0.01)) is None
    # ...while a bound below it keeps the instrument.
    assert BollPercentBScreener().evaluate(df, BollPercentBParams(min_value=pb - 0.01)) is not None


def test_max_value_filters():
    df = _df(_RISING)
    pb = BollPercentBScreener().evaluate(df, BollPercentBParams()).score
    # An upper bound below the actual %B excludes the instrument...
    assert BollPercentBScreener().evaluate(df, BollPercentBParams(max_value=pb - 0.01)) is None
    # ...while a bound above it keeps the instrument.
    assert BollPercentBScreener().evaluate(df, BollPercentBParams(max_value=pb + 0.01)) is not None


def test_percent_b_below_zero_not_clamped():
    # A sharp final drop drives the close below the lower band -> %B < 0.
    df = _df([100.0] * 299 + [50.0])
    hit = BollPercentBScreener().evaluate(df, BollPercentBParams())
    assert hit is not None
    assert hit.score < 0
    assert hit.snapshot["close"] < hit.snapshot["lower"]


def test_percent_b_above_one_not_clamped():
    # A sharp final spike drives the close above the upper band -> %B > 1.
    df = _df([100.0] * 299 + [150.0])
    hit = BollPercentBScreener().evaluate(df, BollPercentBParams())
    assert hit is not None
    assert hit.score > 1
    assert hit.snapshot["close"] > hit.snapshot["upper"]


def test_zero_band_width_skipped():
    # A constant window collapses the bands (upper == lower); %B would divide by
    # zero, so the instrument is skipped.
    assert BollPercentBScreener().evaluate(_df([100.0] * 300), BollPercentBParams()) is None


def test_insufficient_bars_skipped():
    assert BollPercentBScreener().evaluate(_df([1, 2, 3]), BollPercentBParams()) is None


def test_required_bars_scales_with_frequency():
    screener = BollPercentBScreener()
    params = BollPercentBParams()
    # Daily keeps the historical ~1-trading-year warm-up.
    assert screener.required_bars(params, "1d") == 250
    # Coarser bars express the same calendar span, not the same bar count: 250
    # weekly bars would demand ~4.8 years of listing history.
    assert screener.required_bars(params, "1w") == 52
    assert screener.required_bars(params, "1M") == 40


def test_weekly_evaluates_young_instrument():
    # ~2.5 years of weekly bars: far short of the old flat 250-bar gate, but
    # ample for a 20-period band.
    df = _df(_RISING[:130])
    assert BollPercentBScreener().evaluate(df, BollPercentBParams(), "1w") is not None
    assert BollPercentBScreener().evaluate(df, BollPercentBParams(), "1d") is None


def test_longer_period_needs_more_bars():
    params = BollPercentBParams(period=60)
    screener = BollPercentBScreener()
    assert screener.required_bars(params, "1w") == 120
    assert screener.evaluate(_df(_RISING[:100]), params, "1w") is None
    assert screener.evaluate(_df(_RISING[:130]), params, "1w") is not None


def test_boll_percent_b_in_descriptors():
    by_name = {d["name"]: d for d in ScreeningService().describe_screeners()}
    assert "boll_percent_b" in by_name
    params = {p["name"]: p for p in by_name["boll_percent_b"]["params"]}
    assert params["period"]["type"] == "enum"
    assert {o["value"] for o in params["period"]["options"]} == {20, 60}
    assert params["std"]["type"] == "enum"
    assert {o["value"] for o in params["std"]["options"]} == {1.5, 2.0, 2.5}
    assert params["min_value"]["type"] == "float"
    assert params["max_value"]["type"] == "float"
