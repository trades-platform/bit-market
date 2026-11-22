import math
import warnings
from unittest.mock import AsyncMock

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from app.services.indicators import min_bars_for
from app.services.kline.cache import clean_ohlcv
from app.services.screening.provider import SUPPORTED_FREQUENCIES
from app.services.screening.screeners import rsrs_momentum as rsrs_module
from app.services.screening.screeners.rsrs_momentum import RsrsMomentumParams, RsrsMomentumScreener
from app.services.screening.service import _DEEPEST_SCREENER_WINDOW, ScreeningService, ScreenJobSpec, _eval_single
from app.services.strategy.momentum.bars import Bars
from app.services.strategy.momentum.scorers import rsrs_momentum_score
from tests.momentum_helpers import dec_list, frame_from_json, load_fixture

SCREENER = RsrsMomentumScreener()


def _frame(n_bars=200, seed=7):
    rng = np.random.default_rng(seed)
    low = 10 + np.cumsum(rng.normal(0, 0.1, n_bars))
    high = low + rng.uniform(0.1, 0.5, n_bars)
    index = pd.date_range("2024-01-01", periods=n_bars, freq="D")
    return pd.DataFrame({"open": low, "high": high, "low": low, "close": high, "volume": 1e6}, index=index)


def _scorer_last(df, n, z_window=None):
    h, lo = df[["high"]], df[["low"]]
    return rsrs_momentum_score(Bars(h, h, lo, h), n, z_window=z_window).iloc[-1, 0]


def _eval(df, **params):
    return SCREENER.evaluate(df, RsrsMomentumParams(**params), "1d")


@pytest.mark.parametrize(("n", "z_window"), [(2, None), (25, None), (40, None), (20, 120), (40, 210), (20, 14)])
def test_tail_evaluation_is_bit_identical_to_full_frame_scorer(n, z_window):
    df = _frame(300)
    hit = _eval(df, n=n, z_window=z_window)
    assert hit.score == _scorer_last(df, n, z_window)
    m = 2 * n if z_window is None else z_window
    assert hit.snapshot == {"rsrs": round(hit.score, 4), "n": n, "z_window": m}


def test_matches_source_golden_on_non_degenerate_members():
    golden = load_fixture("scorers.json.gz")
    for code in ("S1", "S2"):
        hit = _eval(frame_from_json(golden["inputs"][code]), n=20)
        assert hit.score == pytest.approx(dec_list(golden["rsrs"]["20"][code])[-1], rel=1e-12, abs=0.0)


@pytest.mark.parametrize(("z_window", "need"), [(None, 60), (120, 140)])
def test_warmup_is_n_plus_m_on_every_frequency(z_window, need):
    params = RsrsMomentumParams(n=20, z_window=z_window)
    assert {SCREENER.required_bars(params, f) for f in ("1m", "1d", "1w", "1M")} == {need}
    short = _frame(need - 1)
    assert not SCREENER.has_usable_data(short, params) and _eval(short, n=20, z_window=z_window) is None
    assert _eval_single(SCREENER, params, "1d", need, {"A": short}, {"A": "A"})[1] == ["A"]
    assert _eval(_frame(need), n=20, z_window=z_window) is not None
    assert _eval(_frame(0), n=20, z_window=z_window) is None


def test_window_caps_and_bad_params_are_rejected():
    # The default never deepens a batch; the widest z window stays within the intraday/daily floor.
    assert all(3 * 40 <= min_bars_for(f, [_DEEPEST_SCREENER_WINDOW]) for f in SUPPORTED_FREQUENCIES)
    assert all(40 + 210 <= min_bars_for(f, [_DEEPEST_SCREENER_WINDOW]) for f in SUPPORTED_FREQUENCIES
               if f not in ("1w", "1M"))
    for bad in ({"n": 1}, {"n": 41}, {"z_window": 1}, {"z_window": 211}, {"min_value": math.nan},
                {"max_value": math.inf}):
        with pytest.raises(ValidationError):
            RsrsMomentumParams(**bad)


@pytest.mark.parametrize("bad", [math.nan, math.inf, "x", 10**400, 1 + 2j, True])
def test_unusable_tail_value_is_skipped_without_raising(bad):
    df = _frame().astype({"low": object})
    df.iloc[-1, df.columns.get_loc("low")] = bad
    assert not SCREENER.has_usable_data(df, RsrsMomentumParams())
    assert _eval(df) is None


def test_missing_or_duplicate_columns_and_early_bad_values():
    df = _frame()
    assert _eval(df.drop(columns="low")) is None
    duplicated = pd.concat([df, df[["high"]]], axis=1)
    assert not SCREENER.has_usable_data(duplicated, RsrsMomentumParams()) and _eval(duplicated) is None
    for low in (pd.Categorical([*df["low"].iloc[:-1], True]), df.index.to_numpy()):
        assert _eval(df.assign(low=low)) is None
    early = df.copy()
    early.iloc[10, early.columns.get_loc("high")] = np.nan
    assert _eval(early).score == _eval(df.iloc[-60:]).score


@pytest.mark.parametrize(("n", "column", "value"), [(20, "low", 0.1), (25, "high", 12.34)])
def test_non_dyadic_flat_window_is_not_a_hit(n, column, value):
    df = _frame()
    df.iloc[-n:, df.columns.get_loc(column)] = value
    if column == "low":
        df["high"] = np.maximum(df["high"], 0.5)
    else:
        df["low"] = np.minimum(df["low"], 12.0)
    assert np.isfinite(_scorer_last(df, n))  # the raw scorer gives a spurious finite value
    assert _eval(df, n=n) is None


def test_flat_window_check_spans_exactly_the_m_windows_of_z120():
    def flat_low(rows):
        df = _frame()
        df.iloc[rows, df.columns.get_loc("low")] = 0.1
        df["high"] = np.maximum(df["high"], 0.5)
        return df

    assert _eval(flat_low(slice(-139, -119)), n=20, z_window=120) is None   # first of the M=120 windows
    hit = _eval(flat_low(slice(-140, -120)), n=20, z_window=120)            # one bar before the n+M-1 span
    assert hit is not None and np.isfinite(hit.score)


def test_zero_variance_and_extreme_values_are_silent_non_hits():
    line = _frame()
    line["low"] = np.arange(200.0)
    line["high"] = line["low"] + 1.0
    huge = _frame()
    huge[["high", "low"]] *= 1e200
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert _eval(line) is None
        assert _eval(huge) is None


def test_bounds_are_inclusive_and_inverted_range_is_empty_and_negative_zero_is_normalised(monkeypatch):
    df = _frame()
    z = _eval(df).score
    assert _eval(df, min_value=z) is not None and _eval(df, max_value=z) is not None
    assert _eval(df, min_value=np.nextafter(z, np.inf)) is None
    assert _eval(df, min_value=1.0, max_value=-1.0) is None
    for raw in (-0.0, -1e-6):
        monkeypatch.setattr(
            rsrs_module, "rsrs_momentum_score", lambda bars, n, raw=raw, **_: pd.DataFrame({"x": [raw]})
        )
        hit = _eval(df)
        assert math.copysign(1.0, hit.snapshot["rsrs"]) == 1.0
        assert math.copysign(1.0, hit.score) == (1.0 if raw == 0 else -1.0)


class _DepthProvider:
    def __init__(self, data):
        self.data, self.depth = data, {}

    def fetch(self, codes, min_bars=60, freq=None, *, markets=None):
        self.depth[freq] = min_bars
        return {c: df for c, df in self.data.items() if c in codes}, []


async def test_run_batch_depth_cleaning_and_errors():
    raw_bad_tail = _frame(seed=1)
    raw_bad_tail.iloc[-1, raw_bad_tail.columns.get_loc("high")] = np.nan
    data = {f"C{i}": clean_ohlcv(_frame(seed=i)) for i in range(2, 6)}
    data |= {"CLEANED": clean_ohlcv(raw_bad_tail), "SHORT": clean_ohlcv(_frame(50)), "MID": clean_ohlcv(_frame(130))}
    provider = _DepthProvider(data)
    jobs = [
        ScreenJobSpec("rsrs_momentum", "1w", {"n": 40}),
        ScreenJobSpec("rsrs_momentum", "1d", {"n": 41}),
        ScreenJobSpec("ma_cross", "1d", {}),
        ScreenJobSpec("rsrs_momentum", "1M", {"n": 20, "z_window": 120}),
    ]
    outcomes = await ScreeningService(provider=provider).run_batch(
        session=AsyncMock(), user_id=1, group_ids=[], jobs=jobs, codes=list(data)
    )
    weekly, too_wide, ma, monthly = outcomes
    assert provider.depth["1w"] == min_bars_for("1w", [_DEEPEST_SCREENER_WINDOW]) == 120
    assert provider.depth["1M"] == 140   # n + M above the 120 floor deepens the fetch
    assert too_wide.run is None and too_wide.error and ma.error is None
    assert weekly.run.skipped == ["SHORT"] and "CLEANED" not in weekly.run.skipped
    assert {r.code for r in weekly.run.results} == {"C2", "C3", "C4", "C5", "CLEANED", "MID"}
    # MID's 130 bars cover 1w's n=40 (120) but not 1M's n+M = 140.
    assert monthly.error is None and sorted(monthly.run.skipped) == ["MID", "SHORT"]
    assert {r.code for r in monthly.run.results} == {"C2", "C3", "C4", "C5", "CLEANED"}
    assert all(r.snapshot["z_window"] == 120 and r.snapshot["n"] == 20 for r in monthly.run.results)
    scores = [r.score for r in weekly.run.results]
    assert scores == sorted(scores, reverse=True)
