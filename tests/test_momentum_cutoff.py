"""Cutoff validation and today's-bar synthesis (task 2.4)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.services.strategy.momentum import ConfigurationError, synthesize_today, validate_cutoff
from tests.momentum_helpers import dec_list, load_fixture


def _day_minutes():
    data = load_fixture("tickflow_day.json.gz")
    m = data["minutes"]
    index = pd.DatetimeIndex(pd.to_datetime(m["labels"]))
    frame = pd.DataFrame({f: m[f] for f in ("open", "high", "low", "close", "volume", "amount")}, index=index)
    return data, frame


@pytest.mark.parametrize("label", ["09:31", "11:30", "13:01", "14:50", "14:59"])
def test_valid_cutoffs(label):
    assert validate_cutoff(label) == label


@pytest.mark.parametrize("label", ["09:30", "11:31", "12:00", "13:00", "15:00", "14:5", "2:50", "25:00", "x"])
def test_invalid_cutoffs_name_the_ranges(label):
    with pytest.raises(ConfigurationError) as err:
        validate_cutoff(label)
    assert "HH:MM" in str(err.value) or "09:31-11:30" in str(err.value)


def test_fixture_has_tickflow_shape():
    _, frame = _day_minutes()
    clock = [t.strftime("%H:%M") for t in frame.index]
    assert len(clock) == 241
    assert clock[0] == "09:30" and clock[1] == "09:31" and clock[-1] == "15:00"
    assert "11:30" in clock and "13:00" not in clock and "13:01" in clock


def test_full_day_synthesis_equals_the_official_daily():
    data, frame = _day_minutes()
    bar = synthesize_today(frame, "15:00")
    daily = data["daily"]
    for field in ("open", "high", "low", "close"):
        assert bar[field] == pytest.approx(daily[field], rel=1e-12), field
    assert bar["volume"] == pytest.approx(daily["volume"], rel=1e-9)


def test_cutoff_synthesis_uses_bars_up_to_and_including_the_cutoff():
    _, frame = _day_minutes()
    bar = synthesize_today(frame, "14:50")
    upto = frame[[t.strftime("%H:%M") <= "14:50" for t in frame.index]]
    assert bar["open"] == frame["open"].iloc[0]                 # the 09:30 auction bar is included
    assert bar["close"] == upto["close"].iloc[-1]
    assert bar["high"] == upto["high"].max() and bar["low"] == upto["low"].min()
    assert bar["volume"] == pytest.approx(upto["volume"].sum())
    assert bar["last_label"] == "14:50"


def test_no_bar_before_the_boundary():
    _, frame = _day_minutes()
    assert synthesize_today(frame, "09:00") is None
    assert synthesize_today(frame.iloc[0:0], "14:50") is None


GOLDEN = load_fixture("cutoff.json.gz")


def _variant(name):
    v = GOLDEN["variants"][name]
    index = pd.DatetimeIndex(pd.to_datetime(v["labels"]))
    return pd.DataFrame({f: dec_list(v[f]) for f in ("open", "high", "low", "close", "volume", "amount")},
                        index=index)


@pytest.mark.parametrize("variant", ["intact", "missing_first_open", "missing_close_with_fields",
                                     "missing_final_close"])
@pytest.mark.parametrize("cutoff", ["10:00", "14:50", "15:00"])
def test_every_field_matches_source_minutes_to_cutoff(variant, cutoff):
    bar = synthesize_today(_variant(variant), cutoff)
    expected = GOLDEN["expected"][variant][cutoff]
    for field, value in expected.items():
        if value is None:
            assert np.isnan(bar[field]), field
        else:
            assert bar[field] == pytest.approx(value, rel=1e-12, abs=0), (variant, cutoff, field)


def test_minute_with_missing_close_still_contributes_its_other_fields():
    bar = synthesize_today(_variant("missing_close_with_fields"), "10:00")
    assert bar["high"] >= 30.0 and bar["low"] <= 8.0
    intact = synthesize_today(_variant("intact"), "10:00")
    idx = [t.strftime("%H:%M") for t in _variant("intact").index].index("09:31")
    assert bar["volume"] == pytest.approx(intact["volume"] - _variant("intact")["volume"].iloc[idx] + 500.0)


def test_last_label_is_the_last_minute_with_a_close():
    bar = synthesize_today(_variant("missing_final_close"), "14:50")
    assert bar["last_label"] == "14:48"
    assert synthesize_today(_variant("missing_first_open"), "14:50")["last_label"] == "14:50"
