"""Panel preparation: alignment, warm-up trim before fill, scoring vs execution views (task 1.2)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.services.strategy.momentum import InsufficientHistoryError, TodayBars, align, prepare
from tests.momentum_helpers import bars


def test_align_union_of_dates_in_pool_order():
    a = bars([1, 2, 3, 4])
    b = bars([5, 6], index=a.index[[1, 3]])
    raw = align({"B": b, "A": a}, ["A", "B"])
    assert list(raw["close"].columns) == ["A", "B"]
    assert raw["close"].index.equals(a.index)
    assert np.isnan(raw["close"]["B"].iloc[0]) and np.isnan(raw["close"]["B"].iloc[2])


def test_late_listing_stays_nan_until_its_first_bar():
    a = bars(np.arange(1, 11))
    late = bars([50, 51, 52], index=a.index[7:])
    panel = prepare({"A": a, "L": late}, ["A", "L"], a.index[5], history=3)
    assert panel.start_index == 3
    assert panel.scoring.close["L"].iloc[:panel.start_index + 2].isna().all()
    assert panel.first_dates["L"] == a.index[7]


def test_one_day_suspension_is_filled_for_scoring_but_not_for_execution():
    a = bars([10, 11, 12, 13, 14, 15])
    b = bars([20, 21, 22, 23, 24, 25]).drop(index=a.index[3])
    panel = prepare({"A": a, "B": b}, ["A", "B"], a.index[2], history=2)
    day = a.index[3]
    assert panel.scoring.close.loc[day, "B"] == 22
    assert np.isnan(panel.raw["close"].loc[day, "B"])
    assert np.isnan(panel.raw["volume"].loc[day, "B"])


def test_price_before_the_trim_boundary_is_not_carried_forward():
    a = bars(np.arange(1.0, 31.0))
    gap = bars(np.arange(100.0, 130.0)).drop(index=a.index[10:25])   # missing across the boundary
    panel = prepare({"A": a, "G": gap}, ["A", "G"], a.index[20], history=5)  # trim at bar 15
    assert panel.index[0] == a.index[15]
    assert panel.scoring.close["G"].iloc[:10].isna().all()           # nothing older than bar 15 carried
    assert panel.scoring.close["G"].iloc[10] == 125.0
    untrimmed = pd.DataFrame({"G": gap.close}).reindex(a.index).ffill()
    assert untrimmed["G"].iloc[15] == 109.0                          # what a fill-before-trim would do


def test_extra_history_before_the_trim_changes_nothing():
    a = bars(np.linspace(10, 20, 60))
    short = {"A": a.iloc[30:]}
    long = {"A": a}
    p1 = prepare(short, ["A"], a.index[40], history=10)
    p2 = prepare(long, ["A"], a.index[40], history=10)
    pd.testing.assert_frame_equal(p1.scoring.close, p2.scoring.close)
    pd.testing.assert_frame_equal(p1.raw["close"], p2.raw["close"])


def test_insufficient_history_names_required_received_and_earliest():
    a = bars(np.arange(1, 50))
    with pytest.raises(InsufficientHistoryError) as err:
        prepare({"A": a}, ["A"], a.index[41], history=75)
    message = str(err.value)
    assert "75" in message and "41" in message and str(a.index[0].date()) in message


def test_start_after_last_bar_fails():
    a = bars(np.arange(1, 10))
    with pytest.raises(InsufficientHistoryError):
        prepare({"A": a}, ["A"], a.index[-1] + pd.Timedelta(days=5), history=2)


def test_today_bar_replaces_the_official_row_and_absent_members_are_not_tradable():
    a = bars([10, 11, 12, 13])
    b = bars([20, 21, 22, 23])
    today = TodayBars(a.index[-1], {"A": {"open": 12.5, "high": 13.5, "low": 12.4, "close": 13.2,
                                          "volume": 5e5, "amount": 6.6e6}})
    panel = prepare({"A": a, "B": b}, ["A", "B"], a.index[2], history=2, today=today)
    last = a.index[-1]
    assert panel.raw["close"].loc[last, "A"] == 13.2
    assert np.isnan(panel.raw["close"].loc[last, "B"])       # official row dropped, no minutes today
    assert panel.scoring.close.loc[last, "B"] == 22           # carried for scoring
