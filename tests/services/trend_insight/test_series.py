"""bars_from_kline (§6.4)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.services.strategy.momentum.errors import ConfigurationError
from app.services.trend_insight import bars_from_kline, result_from_kline


def _df(index, closes):
    closes = np.asarray(closes, dtype=float)
    return pd.DataFrame({"open": closes, "high": closes + 1, "low": closes - 1, "close": closes}, index=index)


def test_sorts_and_keeps_last_duplicate():
    idx = pd.DatetimeIndex(["2024-01-03", "2024-01-02", "2024-01-03", "2024-01-04"])
    bars = bars_from_kline(_df(idx, [1, 2, 3, 4]))
    assert list(bars.close.index.strftime("%m-%d")) == ["01-02", "01-03", "01-04"]
    assert list(bars.close["x"]) == [2.0, 3.0, 4.0]
    assert list(bars.close.columns) == ["x"]


def test_drops_rows_with_any_nan_price_and_never_fills():
    idx = pd.bdate_range("2024-01-01", periods=4)
    df = _df(idx, [1, 2, 3, 4])
    df.loc[idx[1], "high"] = np.nan
    bars = bars_from_kline(df)
    assert idx[1] not in bars.close.index
    assert list(bars.open["x"]) == [1.0, 3.0, 4.0]


def test_keeps_intraday_timestamps():
    idx = pd.DatetimeIndex(["2024-01-02 10:30", "2024-01-02 11:30", "2024-01-02 14:00"])
    bars = bars_from_kline(_df(idx, [1, 2, 3]))
    assert len(bars.close) == 3 and bars.close.index[1].hour == 11


def test_missing_column_or_index_raises():
    idx = pd.bdate_range("2024-01-01", periods=2)
    with pytest.raises(ConfigurationError):
        bars_from_kline(_df(idx, [1, 2]).drop(columns="low"))
    with pytest.raises(ConfigurationError):
        bars_from_kline(_df(idx, [1, 2]).reset_index(drop=True))


def test_result_from_kline():
    idx = pd.bdate_range("2024-01-01", periods=2)
    assert result_from_kline(None).status == "no_data"
    assert result_from_kline(_df(idx, [1, 2]).iloc[:0]).status == "no_data"
    assert result_from_kline(_df(idx, [np.nan, np.nan])).status == "no_data"
    bad = result_from_kline(_df(idx, [1, 2]).drop(columns="open"))
    assert bad.status == "error" and "open" in bad.detail
    ok = result_from_kline(_df(idx, [1, 2]))
    assert ok.status == "ok" and len(ok.bars.close) == 2


# ------------------------------------------------------------- independent review (Gemini) phase 1
def test_nat_timestamps_and_infinite_prices_are_missing_bars():
    from app.services.trend_insight import Subject, compute, label, make_brief, resolve_profile

    idx = pd.DatetimeIndex(["2024-01-01", pd.NaT, "2024-01-03", "2024-01-02", "2024-01-04"])
    df = _df(idx, [1, 2, 3, 4, 5])
    df.loc[df.index[2], "high"] = np.inf
    df.loc[df.index[4], "low"] = -np.inf
    bars = bars_from_kline(df)
    assert list(bars.close.index.strftime("%m-%d")) == ["01-01", "01-02"]
    assert bars.close.index.notna().all() and np.isfinite(bars.high.to_numpy()).all()
    frame = compute(bars, resolve_profile("default"))
    brief = make_brief(frame, label(frame), subject=Subject("X"))
    assert brief.recent["date"][-1] == "2024-01-02"


def test_string_inf_and_non_numeric_prices_are_dropped_not_errors():
    idx = pd.bdate_range("2024-01-01", periods=3)
    df = _df(idx, [1, 2, 3]).astype(object)
    df.loc[idx[0], "close"] = "inf"
    df.loc[idx[1], "open"] = "x"
    assert list(bars_from_kline(df).close["x"]) == [3.0]
    assert result_from_kline(_df(idx, [1, 2, 3]).assign(close="x")).status == "no_data"
    assert result_from_kline(_df(pd.DatetimeIndex([pd.NaT, pd.NaT]), [1, 2])).status == "no_data"
