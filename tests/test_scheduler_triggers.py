"""Tests for scheduler trigger expansion."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.services.scheduler.triggers import (
    build_trigger,
    parse_after_job_parent,
    parse_duration,
    windowed_points,
)

TZ = ZoneInfo("Asia/Shanghai")


def _next_fires(trig, start, count):
    """Collect the next ``count`` fire times as ``(h, m, s)`` tuples."""
    fires = []
    cur = start
    for _ in range(count):
        nxt = trig.get_next_fire_time(None, cur)
        fires.append((nxt.hour, nxt.minute, nxt.second))
        cur = nxt + timedelta(seconds=1)
    return fires


def test_parse_duration_forms():
    assert parse_duration("30s").total_seconds() == 30
    assert parse_duration("5m").total_seconds() == 300
    assert parse_duration("1h").total_seconds() == 3600
    assert parse_duration("-30s").total_seconds() == -30
    assert parse_duration(None).total_seconds() == 0
    assert parse_duration(45).total_seconds() == 45


@pytest.mark.parametrize("text", ["5x", "1M"])
def test_parse_duration_invalid(text):
    """`1M` is a month in the period vocabulary, and no duration at all here.

    It used to match the minute unit case-insensitively, so a monthly job with a
    windowed trigger stepped every minute of the session instead of being
    refused; lowercase units (`test_parse_duration_forms`) are unaffected.
    """
    with pytest.raises(ValueError):
        parse_duration(text)


def test_negative_offset_crosses_minute():
    pts = windowed_points([["09:30", "09:31"]], "30s", "-30s")
    assert pts[0] == (9, 29, 30)
    assert (9, 30, 0) in pts


def test_skip_first_drops_session_start():
    pts = windowed_points([["09:30", "09:31"]], "30s", None, skip_first=True)
    assert (9, 30, 0) not in pts
    assert pts[0] == (9, 30, 30)


def test_multi_session_dedup_excludes_lunch():
    pts = windowed_points([["09:30", "11:30"], ["13:00", "15:00"]], "30m", "5s")
    # No point falls inside the 11:30-13:00 lunch break.
    assert not any(h == 12 for h, _, _ in pts)
    # No duplicate fire points.
    assert len(pts) == len(set(pts))


def test_every_must_be_positive():
    with pytest.raises(ValueError):
        windowed_points([["09:30", "10:00"]], "0s")


def test_fixed_time_weekend_suppressed():
    trig = build_trigger("fixed_time", {"time": "15:05:00"})
    saturday = datetime(2025, 1, 4, 9, 0, tzinfo=TZ)
    nxt = trig.get_next_fire_time(None, saturday)
    # Next fire jumps to Monday, never Saturday/Sunday.
    assert nxt.weekday() == 0
    assert (nxt.hour, nxt.minute, nxt.second) == (15, 5, 0)


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ({"every": "1h", "offset": "-30s"}, (9, 29, 30)),
        ({"every": "1h"}, (9, 29, 55)),  # offset defaults to -5s
    ],
)
def test_windowed_offset(spec, expected):
    trig = build_trigger("windowed", {"sessions": [["09:30", "11:30"]], **spec})
    friday = datetime(2025, 1, 3, 9, 0, tzinfo=TZ)
    nxt = trig.get_next_fire_time(None, friday)
    assert (nxt.hour, nxt.minute, nxt.second) == expected


@pytest.mark.parametrize(
    ("every", "expected"),
    [
        (None, [(9, 30, 0), (9, 45, 0), (10, 0, 0)]),  # steps by the job frequency
        ("30m", [(9, 30, 0), (10, 0, 0)]),  # an explicit `every` overrides it
    ],
)
def test_windowed_every_and_frequency(every, expected):
    spec = {"sessions": [["09:30", "10:00"]], "offset": "0s"}
    if every:
        spec["every"] = every
    trig = build_trigger("windowed", spec, frequency="15m")
    fires = _next_fires(trig, datetime(2025, 1, 3, 9, 0, tzinfo=TZ), len(expected))
    assert fires == expected


def test_windowed_missing_every_without_frequency_raises():
    with pytest.raises(ValueError):
        build_trigger("windowed", {"sessions": [["09:30", "10:00"]]})


def test_after_job_has_no_clock_trigger():
    # after_job rows are started on parent completion, never clock-scheduled.
    with pytest.raises(ValueError):
        build_trigger("after_job", {"parent_id": 7})


def test_parse_after_job_parent_valid():
    assert parse_after_job_parent({"parent_id": 7}) == 7


@pytest.mark.parametrize("params", [{}, {"parent_id": 0}, {"parent_id": -1}, {"parent_id": "7"}, {"parent_id": True}])
def test_parse_after_job_parent_invalid(params):
    with pytest.raises(ValueError):
        parse_after_job_parent(params)


def test_unknown_kind_raises():
    with pytest.raises(ValueError):
        build_trigger("bogus", {})
