"""Tests for the pure relative-strength math (alignment, RS series)."""

import pandas as pd

from app.services.analysis.relative_strength import (
    align_dates,
    compute_rs,
    daily_normalized,
    rs_series,
    rs_series_at,
)


def _frame(closes: list[float], start: str = "2024-01-01") -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq="D")
    series = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame(
        {
            "open": series,
            "high": series * 1.01,
            "low": series * 0.99,
            "close": series,
            "volume": 1000.0,
        },
        index=idx,
    )


def _flat_bench(n: int = 10, level: float = 100.0) -> pd.DataFrame:
    return _frame([level] * n)


def test_ratio_above_own_ma_gives_positive_rs():
    # Stock rising while the benchmark is flat: the ratio climbs above its own
    # average, so the latest RS is positive.
    frame = rs_series(_frame([10, 11, 12, 13, 14, 15, 16, 17]), _flat_bench(8), 3)
    assert frame["rs"].iloc[-1] > 0


def test_ratio_below_own_ma_gives_negative_rs():
    frame = rs_series(_frame([17, 16, 15, 14, 13, 12, 11, 10]), _flat_bench(8), 3)
    assert frame["rs"].iloc[-1] < 0


def test_ratio_at_own_ma_gives_zero_rs():
    # Constant closes both sides: the ratio equals its own average exactly.
    frame = rs_series(_frame([20.0] * 6), _frame([100.0] * 6), 3)
    assert frame["rs"].iloc[-1] == 0.0


def test_warmup_leaves_window_minus_one_nulls():
    frame = rs_series(_frame([10, 11, 12, 13, 14, 15, 16, 17]), _flat_bench(8), 5)
    assert frame["rs"].isna().sum() == 4
    assert frame["ratio_ma"].isna().sum() == 4
    assert frame["ratio"].isna().sum() == 0
    assert not pd.isna(frame["rs"].iloc[4])


def test_shorter_than_window_yields_ratio_without_rs():
    frame = rs_series(_frame([10, 11, 12]), _flat_bench(3), 5)
    assert frame["ratio"].notna().all()
    assert frame["rs"].isna().all()


def test_suspension_date_is_excluded_not_filled():
    # The stock has no bar on day 5 of a 10-day benchmark series: that date
    # must drop out of the alignment entirely rather than being filled.
    stock = _frame([10, 11, 12, 13, 14, 15, 16, 17, 18, 19])
    dropped = stock.index[4]
    stock = stock.drop(index=[dropped])
    joined = align_dates(stock, _flat_bench(10))
    assert len(joined) == 9
    assert dropped not in joined.index
    frame = compute_rs(joined["stock"], joined["bench"], 3)
    # The SMA input also skips the missing date: no fabricated flat ratio.
    assert len(frame) == 9


def test_window_parameter_changes_rs_not_ratio():
    stock = _frame([10, 11, 12, 13, 12, 14, 15, 16])
    bench = _flat_bench(8)
    narrow = rs_series(stock, bench, 3)
    wide = rs_series(stock, bench, 6)
    assert narrow["ratio"].equals(wide["ratio"])
    assert not narrow["rs"].dropna().equals(wide["rs"].dropna())


def test_no_common_dates_returns_none():
    stock = _frame([10, 11], start="2024-01-01")
    bench = _frame([100, 100], start="2030-01-01")
    assert rs_series(stock, bench, 3) is None


# --- rs_series_at: the frequency-aware entry (rs-screening task 1.1) ---------------


def test_daily_family_joins_cross_anchored_frames_on_dates():
    # A stock frame anchored at the 15:00 close (nanhua style) against an
    # index frame anchored at midnight: the daily-family policy joins on
    # common trading DATES, so every day pairs despite the differing
    # time-of-day anchors.
    stock = _frame([10.0, 11.0, 12.0, 13.0, 14.0], start="2024-01-01 15:00")
    bench = _flat_bench(5)  # midnight-anchored
    joined = align_dates(daily_normalized(stock), daily_normalized(bench))
    assert len(joined) == 5  # all five dates pair


def test_rs_series_at_dispatches_by_frequency():
    stock = _frame([10.0 + i for i in range(8)], start="2024-01-01 15:00")
    bench = _flat_bench(8)
    daily = rs_series_at(stock, bench, 3, "1d")
    plain = rs_series(daily_normalized(stock), daily_normalized(bench), 3)
    assert daily is not None and daily["rs"].equals(plain["rs"])
    # An intraday frequency keeps native stamps: a 15:00-anchored stock
    # against a midnight-anchored bench has NO common timestamp at all.
    intraday = rs_series_at(stock, bench, 3, "2h")
    assert intraday is None or intraday.empty


def test_intraday_joins_on_exact_timestamps():
    idx = pd.date_range("2024-01-02 10:00", periods=6, freq="2h")
    stock = pd.DataFrame({"close": pd.Series([10.0 + i for i in range(6)], index=idx, dtype=float)})
    bench = pd.DataFrame({"close": pd.Series([100.0] * 6, index=idx, dtype=float)})
    # One bench bar lands off-grid: exact-timestamp joining drops it (and
    # its stock counterpart) rather than pairing the wrong stamps.
    bench_off = bench.copy()
    bench_off.index = bench_off.index[:-1].append(pd.DatetimeIndex([bench.index[-1] + pd.Timedelta(minutes=1)]))
    frame = rs_series_at(stock, bench_off, 3, "2h")
    assert frame is not None and len(frame) == 5
