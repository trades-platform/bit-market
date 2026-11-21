"""Tests for ``ma_cross_candle``: the counter-trend candle after a moving-average cross.

Most fixtures use ``fast=1, slow=2``: SMA(1) is the close and SMA(2) the mean of
the last two closes, so the cross state of a bar is simply "did it close at or
above the previous close" -- a rise is golden, a fall is dead. That makes the
position after the cross a matter of counting rises and falls, while the
candle colour is set independently through ``open``.
"""

from __future__ import annotations

import math
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import structlog
from core_data import Frequency
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.crud import group as group_crud
from app.crud import instrument as instrument_crud
from app.crud.exceptions import ValidationError
from app.crud.scheduled_job import create_job, update_job
from app.crud.user import create_user
from app.models.instrument import Group, Instrument, InstrumentGroupLink, InstrumentType
from app.models.scheduled_job import JobRun, ScheduledJob
from app.models.user import User
from app.scheduler.prewarm import KlinePrewarmer
from app.services.scheduler.cache import KlineCache
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs import bootstrap_jobs
from app.services.scheduler.jobs._params import check_email_params
from app.services.scheduler.jobs.ma_cross_candle import (
    _DAYS_PER_BAR,
    _bars_needed,
    _candle,
    _cross_days,
    _evaluate,
    _lookback_pct,
    _pct_change,
    ma_cross_candle,
    validate,
)
from app.services.scheduler.registry import job_registry
from app.services.scheduler.runner import JobRuntime, run_job
from app.services.scheduler.universe import market_for

FAST, SLOW = 1, 2
EMPTY_VERDICT = {
    "cross": None,
    "cross_bars": 0,
    "cross_observed": False,
    "candle": None,
    "matched": False,
}


# --- fixtures -----------------------------------------------------------------


def _run_closes(cross: str, n: int, *, lead: int = 6, start: float = 100.0) -> list[float]:
    """Closes ending in a run of exactly ``n`` bars of ``cross`` state, preceded
    by ``lead`` bars of the opposite state (so the cross is observed)."""
    sign = 1.0 if cross == "dead" else -1.0  # lead direction: up before a dead run
    closes = [start + sign * i for i in range(lead)]
    last = closes[-1]
    closes += [last - sign * 0.5 * (i + 1) for i in range(n)]
    return closes


def _frame(closes: list, marks: dict[int, str] | None = None, opens: list | None = None) -> pd.DataFrame:
    """``open`` defaults to the close (a flat bar); ``marks`` colours bars by index."""
    if opens is None:
        opens = list(closes)
        for index, colour in (marks or {}).items():
            close = closes[index]
            opens[index] = {"bullish": close - 0.1, "bearish": close + 0.1, "flat": close}[colour]
    return pd.DataFrame({"open": opens, "close": closes})


def _pos(k: int, n: int) -> int:
    """Index of position ``k`` (1 = the cross bar) of a trailing run of ``n``."""
    return k - n - 1


def _eval(frame, *, pattern="dead_bullish", lo=2, hi=20, repeat="first", lookback=5, fast=FAST, slow=SLOW):
    return _evaluate(
        frame, fast=fast, slow=slow, lo=lo, hi=hi, pattern=pattern, repeat=repeat, lookback=lookback
    )


def _dead_bullish(n: int = 5, **kw) -> pd.DataFrame:
    return _frame(_run_closes("dead", n, **kw), {-1: "bullish"})


class _FakeKline:
    """Frames by code; ``fail_markets`` raise on ``fetch_many``; every call recorded."""

    def __init__(self, frames=None, *, fail_markets=(), raise_on_fetch=None) -> None:
        self.frames = frames or {}
        self.fail_markets = set(fail_markets)
        self.raise_on_fetch = raise_on_fetch
        self.calls: list[tuple] = []

    async def fetch(self, code, freq, bars=300, market=None):
        self.calls.append(("fetch", code, freq, bars, market))
        if self.raise_on_fetch is not None:
            raise self.raise_on_fetch
        return self.frames.get(code)

    async def fetch_many(self, codes, freq, bars=300, markets=None):
        markets = dict(markets or {})
        self.calls.append(("fetch_many", list(codes), freq, bars, markets))
        if set(markets.values()) & self.fail_markets:
            raise RuntimeError("backend down")
        return {c: self.frames.get(c) for c in codes}


@pytest.fixture
async def _setup():
    """Clean tables; requested only by the tests that touch the database."""
    from app.core.database import async_session, init_db

    bootstrap_jobs()
    await init_db()
    async with async_session() as db:
        await db.execute(delete(JobRun))
        await db.execute(delete(ScheduledJob))
        await db.execute(delete(InstrumentGroupLink))
        await db.execute(delete(Instrument))
        await db.execute(delete(Group))
        await db.execute(delete(User))
        await db.commit()


async def _run(kline, **params):
    from app.core.database import async_session

    params.setdefault("fast", FAST)
    params.setdefault("slow", SLOW)
    async with async_session() as db:
        ctx = JobContext(db=db, kline=kline, settings=get_settings())
        return await ma_cross_candle(ctx, None, frequency=params.pop("frequency", "1d"), **params)


async def _seed_group(codes: list[str], type_=InstrumentType.ETF) -> int:
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "candle_user", "pw12345678")
        group = await group_crud.create_group(db, user.id, "观察", type_)
        for code in codes:
            row = await instrument_crud.create_instrument(db, user.id, type_, code, code)
            await group_crud.add_instrument_to_group(db, user.id, group, row.id)
        return group.id


# --- the pattern ---------------------------------------------------------------


def test_a_bullish_bar_inside_a_dead_run_is_a_dead_bullish_hit():
    verdict, detail = _eval(_dead_bullish(5))
    assert verdict == {
        "cross": "dead", "cross_bars": 5, "cross_observed": True, "candle": "bullish", "matched": True,
    }
    assert detail["pattern"] == "dead_bullish"
    assert detail["cross_bars"] == 5


def test_a_bearish_bar_inside_a_golden_run_is_a_golden_bearish_hit():
    frame = _frame(_run_closes("golden", 4), {-1: "bearish"})
    verdict, detail = _eval(frame, pattern="golden_bearish")
    assert verdict["cross"] == "golden" and verdict["matched"]
    assert detail["pattern"] == "golden_bearish"


def test_a_pattern_only_matches_its_own_side():
    assert not _eval(_dead_bullish(5), pattern="golden_bearish")[0]["matched"]
    golden = _frame(_run_closes("golden", 4), {-1: "bearish"})
    assert not _eval(golden, pattern="dead_bullish")[0]["matched"]
    # A candle in the direction of the state is no counter candle.
    assert not _eval(_frame(_run_closes("dead", 5), {-1: "bearish"}))[0]["matched"]


def test_any_matches_both_and_records_the_actual_pattern():
    _, dead = _eval(_dead_bullish(5), pattern="any")
    _, golden = _eval(_frame(_run_closes("golden", 4), {-1: "bearish"}), pattern="any")
    assert dead["pattern"] == "dead_bullish"
    assert golden["pattern"] == "golden_bearish"


def test_the_cross_bar_itself_is_outside_the_default_window():
    frame = _dead_bullish(1)
    verdict, detail = _eval(frame)
    assert verdict["cross_bars"] == 1 and not verdict["matched"] and detail is None
    assert _eval(frame, lo=1, hi=1)[0]["matched"]


def test_a_position_past_the_window_does_not_match():
    assert not _eval(_dead_bullish(6), hi=5)[0]["matched"]
    assert _eval(_dead_bullish(5), hi=5)[0]["matched"]


# --- repeat ---------------------------------------------------------------------


def test_first_suppresses_a_second_counter_candle_and_every_does_not():
    n = 5
    frame = _frame(_run_closes("dead", n), {_pos(2, n): "bullish", -1: "bullish"})
    assert not _eval(frame, repeat="first")[0]["matched"]
    assert _eval(frame, repeat="every")[0]["matched"]


def test_a_counter_candle_before_the_window_does_not_suppress():
    """``first`` looks at positions lo..n-1 only; the cross bar is outside lo=2."""
    n = 5
    frame = _frame(_run_closes("dead", n), {_pos(1, n): "bullish", -1: "bullish"})
    assert _eval(frame, repeat="first")[0]["matched"]


def test_a_flat_or_unreadable_earlier_bar_does_not_suppress():
    n = 5
    closes = _run_closes("dead", n)
    frame = _frame(closes, {_pos(2, n): "flat", -1: "bullish"})
    frame.loc[len(frame) + _pos(3, n), "open"] = float("nan")
    assert _eval(frame, repeat="first")[0]["matched"]


def test_a_flat_latest_bar_never_matches():
    verdict, detail = _eval(_frame(_run_closes("dead", 5), {-1: "flat"}), pattern="any")
    assert verdict["candle"] == "flat" and not verdict["matched"] and detail is None


# --- bad data -------------------------------------------------------------------


@pytest.mark.parametrize("bad", [float("nan"), "N/A", 10**400])
def test_an_unreadable_open_has_no_candle(bad):
    closes = _run_closes("dead", 5)
    opens = list(closes)
    opens[-1] = bad
    frame = pd.DataFrame({"open": pd.Series(opens, dtype=object), "close": closes})
    verdict, detail = _eval(frame)
    assert verdict["candle"] is None and not verdict["matched"] and detail is None
    assert verdict["cross"] == "dead" and verdict["cross_bars"] == 5


@pytest.mark.parametrize("bad", [float("nan"), "N/A", 10**400])
def test_an_unreadable_latest_close_has_no_state_and_no_candle(bad):
    closes: list = _run_closes("dead", 5)
    closes[-1] = bad
    frame = pd.DataFrame({"open": [1.0] * len(closes), "close": pd.Series(closes, dtype=object)})
    assert _eval(frame) == ({**EMPTY_VERDICT}, None)


def test_a_missing_open_column_has_no_candle():
    frame = pd.DataFrame({"close": _run_closes("dead", 5)})
    verdict, _ = _eval(frame)
    assert verdict["candle"] is None and verdict["cross"] == "dead" and not verdict["matched"]
    assert _candle(frame, -1) is None


@pytest.mark.parametrize(
    "frame",
    [
        None,
        pd.DataFrame(),
        pd.DataFrame({"open": [1.0, 2.0]}),
        pd.DataFrame([[1.0, 2.0, 3.0]] * 5, columns=["open", "close", "close"]),
    ],
    ids=["none", "empty", "no-close", "duplicate-close"],
)
def test_no_usable_frame_is_the_empty_verdict(frame):
    assert _eval(frame) == (EMPTY_VERDICT, None)


@pytest.mark.parametrize("bad", [float("inf"), "N/A"])
def test_a_bad_close_far_before_the_run_is_harmless(bad):
    n = 5
    closes: list = _run_closes("dead", n, lead=10)
    closes[1] = bad
    frame = _frame(closes, {-1: "bullish"})
    frame["close"] = frame["close"].astype(object)
    assert _eval(frame)[0]["matched"]


def test_a_gap_right_before_the_run_leaves_the_cross_unobserved():
    n = 5
    closes = _run_closes("dead", n)
    closes[_pos(1, n) - 1] = float("nan")
    verdict, _ = _eval(_frame(closes, {-1: "bullish"}))
    assert verdict["cross"] == "dead"
    assert verdict["cross_observed"] is False and verdict["cross_bars"] == 0
    assert not verdict["matched"]


def test_a_run_covering_the_whole_frame_is_unobserved():
    """A cross older than the frame: its position would be a guess."""
    closes = [100.0 - i for i in range(30)]
    verdict, _ = _eval(_frame(closes, {-1: "bullish"}), lo=1, hi=1000)
    assert verdict == {
        "cross": "dead", "cross_bars": 0, "cross_observed": False, "candle": "bullish", "matched": False,
    }


def test_the_same_frame_always_gives_the_same_verdict():
    frame = _dead_bullish(5)
    first = _eval(frame)
    assert all(_eval(frame) == first for _ in range(3))
    assert frame.equals(_dead_bullish(5))  # the input is not modified


def test_a_real_period_pair_counts_the_same_way():
    """20/60-like periods (here 3/5) on a trend reversal, not just the 1/2 toy."""
    closes = [10.0 + i for i in range(40)] + [50.0 - 3.0 * i for i in range(8)]
    frame = _frame(closes, {-1: "bullish"})
    verdict, detail = _eval(frame, fast=3, slow=5, hi=20)
    assert verdict["cross"] == "dead" and verdict["cross_observed"]
    assert 2 <= verdict["cross_bars"] <= 8
    assert verdict["matched"] and detail["ma_fast"] < detail["ma_slow"]


# --- cross_days -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("bars", "freq", "days"),
    [(3, "5m", 0.06), (1, "1d", 1.0), (3, "2h", 1.5), (2, "2h", 1.0), (5, "1d", 5.0), (3, "1w", 15.0),
     (2, "1M", 42.0), (1, "1m", 0.01), (4, "15m", 0.25), (4, "30m", 0.5), (4, "60m", 1.0)],
)
def test_cross_days(bars, freq, days):
    value = _cross_days(bars, freq)
    assert value == days and type(value) is float


def test_every_frequency_has_a_days_per_bar():
    assert set(_DAYS_PER_BAR) == {f.value for f in Frequency}


# --- percent changes --------------------------------------------------------------


def test_pct_change_against_the_previous_close():
    assert _pct_change(pd.Series([10.0, 10.185])) == 1.85


@pytest.mark.parametrize("closes", [[10.0], [float("nan"), 10.0], [0.0, 10.0], [-1.0, 10.0]])
def test_pct_change_without_a_usable_previous_close_is_none(closes):
    assert _pct_change(pd.Series(closes, dtype=float)) is None


def test_a_rounded_negative_zero_reads_as_zero():
    value = _pct_change(pd.Series([100000.0, 99999.999]))
    assert value == 0.0 and math.copysign(1.0, value) == 1.0


def test_lookback_pct_is_measured_from_the_window_extreme():
    assert _lookback_pct(pd.Series([10, 9.6, 9.5, 9.8, 9.9, 10.07]), 5, "dead_bullish") == 6.0
    assert _lookback_pct(pd.Series([10, 10.5, 10.2, 10.4, 10.3, 10.08]), 5, "golden_bearish") == -4.0


def test_lookback_pct_skips_bad_closes_and_needs_one_good_one():
    series = pd.Series([float("nan"), 0.0, -3.0, 9.5, float("inf"), 10.45])
    assert _lookback_pct(series, 5, "dead_bullish") == 10.0
    assert _lookback_pct(pd.Series([float("nan"), 0.0, -3.0, 10.0]), 3, "dead_bullish") is None


def test_lookback_pct_needs_the_whole_window():
    frame = _dead_bullish(5, lead=75)
    assert len(frame) == 80
    _, detail = _eval(frame, lookback=100)
    assert detail["lookback_pct"] is None
    assert _eval(frame, lookback=79)[1]["lookback_pct"] is not None


def test_any_measures_lookback_by_the_actual_pattern():
    _, dead = _eval(_dead_bullish(5), pattern="any", lookback=3)
    closes = _run_closes("dead", 5)
    assert dead["lookback_pct"] == round((closes[-1] - min(closes[-4:-1])) / min(closes[-4:-1]) * 100, 2)
    golden = _run_closes("golden", 4)
    _, hit = _eval(_frame(golden, {-1: "bearish"}), pattern="any", lookback=3)
    ref = max(golden[-4:-1])
    assert hit["lookback_pct"] == round((golden[-1] - ref) / ref * 100, 2)


def test_end_to_end_percentages_with_a_zero_previous_close():
    frame = _frame([1.0, 0.0, 2.0], opens=[1.0, 0.0, 3.0])
    verdict, detail = _eval(frame, pattern="golden_bearish", lo=1, hi=1, lookback=2)
    assert verdict["matched"]
    assert detail["pct_change"] is None
    assert detail["lookback_pct"] == 100.0


def test_an_overflowing_percentage_is_none_and_the_hit_stands():
    frame = _frame([2e-310, 1e-310, 1.0], opens=[2e-310, 1e-310, 2.0])
    verdict, detail = _eval(frame, pattern="golden_bearish", lo=1, hi=1, lookback=2)
    assert verdict["matched"]
    assert detail["pct_change"] is None and detail["lookback_pct"] is None


def test_negative_prices_give_negative_percentages_without_affecting_the_hit():
    frame = _frame([1.0, 2.0, -1.0], opens=[1.0, 2.0, -2.0])
    verdict, detail = _eval(frame, pattern="dead_bullish", lo=1, hi=1, lookback=2)
    assert verdict["matched"]
    assert detail["pct_change"] == -150.0
    assert detail["lookback_pct"] == -200.0


# --- validation ------------------------------------------------------------------


def test_bars_needed():
    assert _bars_needed(60, 20, 5) == 120
    assert _bars_needed(60, 20, 400) == 401
    assert _bars_needed(1000, 1000, 1000) == 2001
    assert validate(code="A", frequency="1d")["bars"] == 120


def test_validate_defaults_and_blank_enums():
    out = validate(code=" 000300 ", frequency="1d", pattern=None, repeat="")
    assert out["pattern"] == "dead_bullish" and out["repeat"] == "first"
    assert (out["fast"], out["slow"], out["lo"], out["hi"], out["lookback"]) == (20, 60, 2, 20, 5)
    assert out["target"] == {"code": "000300"}


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"pattern": "dead"}, "pattern"),
        ({"repeat": "always"}, "repeat"),
        ({"fast": 60, "slow": 60}, "fast"),
        ({"slow": 1001}, "slow"),
        ({"fast": 20.0}, "fast"),
        ({"fast": True}, "fast"),
        ({"lookback": 0}, "lookback"),
        ({"lookback": 1001}, "lookback"),
        ({"hit_range": "12"}, "hit_range"),
        ({"hit_range": [0, 20]}, "hit_range"),
        ({"hit_range": [5, 4]}, "hit_range"),
        ({"hit_range": [1, 1001]}, "hit_range"),
        ({"hit_range": [2.0, 20]}, "hit_range"),
        ({"group_id": ""}, "group_id"),
        ({"group_id": True}, "group_id"),
    ],
)
def test_bad_params_are_refused(params, field):
    with pytest.raises(ValueError, match=field):
        validate(code="000300", frequency="1d", **params)


@pytest.mark.usefixtures("_setup")
@pytest.mark.parametrize(
    ("params", "field"),
    [({"fast": True}, "fast"), ({"lookback": None}, "lookback"), ({"email_to": ["not-an-address"]}, "email_to")],
)
async def test_bad_params_are_refused_on_save(params, field):
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValidationError, match=field):
            await _create(db, code="000300", params=params)


@pytest.mark.parametrize(
    ("codes", "fragment"),
    [
        ([["cn_etf", "510300"]], "codes[0]"),
        ([["etf", "510300"], ["etf", "  "]], "codes[1]"),
        ([["etf", 510300]], "codes[0]"),
        ([{"type": "etf", "code": "510300", "name": "x"}], "codes[0]"),
    ],
)
def test_a_bad_codes_entry_is_named(codes, fragment):
    with pytest.raises(ValueError, match=fragment.replace("[", r"\[").replace("]", r"\]")):
        validate(frequency="1d", codes=codes)


def test_codes_are_normalised_and_capped():
    out = validate(frequency="1d", codes=[["etf", " 510300 "], {"type": "cn_stock", "code": "600519"}])
    assert out["target"] == {"codes": [{"type": "etf", "code": "510300"}, {"type": "cn_stock", "code": "600519"}]}
    hundred = [["etf", f"{i:06d}"] for i in range(100)]
    assert len(validate(frequency="1d", codes=hundred)["target"]["codes"]) == 100
    with pytest.raises(ValueError, match="at most 100"):
        validate(frequency="1d", codes=[*hundred, ["etf", "999999"]])
    with pytest.raises(ValueError):
        validate(frequency="1d", codes="")


def test_targets_are_mutually_exclusive():
    with pytest.raises(ValueError, match="exactly one target"):
        validate(code="000300", frequency="1d", codes=[["etf", "510300"]])
    with pytest.raises(ValueError, match="exactly one target"):
        validate(code="000300", frequency="1d", scope_type="etf")
    with pytest.raises(ValueError, match="requires"):
        validate(frequency="1d", scope_type="")
    assert validate(frequency="1d", group_id=3, scope_type="etf")["target"] == {"group_id": 3, "scope_type": "etf"}
    assert validate(code="000300", frequency="1d", scope_type="", codes=[])["target"] == {"code": "000300"}


def test_email_recipients():
    out = validate(code="000300", frequency="1d", email_config="ops", email_to=["a@example.com"])
    assert out["target"] == {"code": "000300"}
    with pytest.raises(ValueError, match="email_to"):
        validate(code="000300", frequency="1d", email_to="")


@pytest.mark.parametrize(
    ("email_config", "email_to", "ok"),
    [
        ("ops", "a@example.com", True),
        (None, ["a@example.com", "b@example.org"], True),
        ("", [], True),  # blank config / empty list = unset
        (None, None, True),
        (None, "", False),  # "" is an (invalid) address, not "unset"
        (None, ["a@example.com", ""], False),
        (None, ["not-an-address"], False),
        (3, None, False),
    ],
)
def test_check_email_params(email_config, email_to, ok):
    if ok:
        check_email_params(email_config, email_to)
    else:
        with pytest.raises(ValueError, match="email_config" if email_config == 3 else "email_to"):
            check_email_params(email_config, email_to)


# --- save, update and the API ---------------------------------------------------


async def _create(db, *, code=None, params=None, frequency="1d"):
    return await create_job(
        db,
        name="candle",
        job_name="ma_cross_candle",
        frequency=frequency,
        trigger_kind="fixed_time",
        trigger_params={"time": "15:05"},
        code=code,
        params=params,
        channels=[],
    )


@pytest.mark.usefixtures("_setup")
async def test_put_switching_targets_follows_the_merge_rules():
    from app.core.database import async_session

    async with async_session() as db:
        single = await _create(db, code="000300")
        with pytest.raises(ValidationError):
            await update_job(db, single, params={"group_id": 3})
        await db.refresh(single)
        assert single.code == "000300"
        single = await update_job(db, single, code=None, params={"group_id": 3})
        assert single.code is None and single.params == {"group_id": 3}

        grouped = await _create(db, params={"group_id": 3})
        for fields in ({"code": "000300"}, {"code": "000300", "params": None}):
            with pytest.raises(ValidationError):
                await update_job(db, grouped, **fields)
            await db.refresh(grouped)
            assert grouped.code is None and grouped.params == {"group_id": 3}
        grouped = await update_job(db, grouped, code="000300", params={})
        assert grouped.code == "000300" and grouped.params == {}

        other = await _create(db, params={"group_id": 3})
        other = await update_job(db, other, code="000300", params={"pattern": "any"})
        assert other.code == "000300"

        listed = await _create(db, params={"codes": [["etf", "510300"]]})
        listed = await update_job(db, listed, params={"group_id": 3})
        assert listed.params == {"group_id": 3}

        with pytest.raises(ValidationError):
            await update_job(db, listed, params={"codes": [["etf", "510300"]], "group_id": 3})


@pytest.fixture
async def _writer(_setup):
    from tests.strategy_helpers import ensure_user

    await ensure_user("candle_writer", "candlewriterpw123")


def test_meta_and_create_without_params(_writer):
    from app.main import app

    client = TestClient(app)
    token = client.post(
        "/api/v1/auth/login", data={"username": "candle_writer", "password": "candlewriterpw123"}
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    meta = client.get("/api/v1/scheduled-jobs/meta", headers=headers).json()
    spec = next(j for j in meta["job_names"] if j["name"] == "ma_cross_candle")
    fields = {f["name"]: f for f in spec["params"]}

    # The form's suggested name: target, timeframe, then the template filled with
    # the enum labels / defaults (AdminScheduledJobView.suggestedCreateName).
    def text(key):
        field = fields[key]
        value = field["default"]
        return next((o["label"] for o in field["options"] if o["value"] == value), str(value))

    what = spec["name_template"]
    for key in ("fast", "slow", "pattern"):
        what = what.replace("{" + key + "}", text(key))
    assert f"000300 日K {what}" == "000300 日K MA20/60死叉后阳线"

    resp = client.post(
        "/api/v1/scheduled-jobs",
        headers=headers,
        json={
            "name": "000300 日K MA20/60死叉后阳线",
            "job_name": "ma_cross_candle",
            "code": "000300",
            "frequency": "1d",
            "trigger_kind": "fixed_time",
            "trigger_params": {"time": "15:05"},
            "channels": [],
            "enabled": False,
        },
    )
    assert resp.status_code == 201, resp.text
    resp = client.post(
        "/api/v1/scheduled-jobs",
        headers=headers,
        json={
            "name": "坏", "job_name": "ma_cross_candle", "code": "000300", "frequency": "1d",
            "trigger_kind": "fixed_time", "trigger_params": {"time": "15:05"},
            "params": {"lookback": None}, "channels": [], "enabled": False,
        },
    )
    assert resp.status_code == 422


# --- running ---------------------------------------------------------------------


async def _row(code="000300", frequency="1d", params=None) -> int:
    """A row written straight into the database, bypassing save-time checks."""
    from app.core.database import async_session

    async with async_session() as db:
        job = ScheduledJob(
            name="candle", job_name="ma_cross_candle", code=code, frequency=frequency,
            trigger_kind="fixed_time", trigger_params={"time": "15:05"},
            params=params or {}, channels=[], enabled=True,
        )
        db.add(job)
        await db.commit()
        return job.id


async def _runs(job_id: int):
    from app.core.database import async_session

    async with async_session() as db:
        runs = (await db.execute(select(JobRun).where(JobRun.job_id == job_id))).scalars().all()
        job = await db.get(ScheduledJob, job_id)
        return runs, job


@pytest.mark.usefixtures("_setup")
@pytest.mark.parametrize(
    ("frequency", "params"),
    [
        ("1d", {"hit_rnage": [2, 20]}),
        ("1d", {"code": "000300"}),
        ("1d", {"lookback": None}),
        ("3d", {}),
    ],
)
async def test_a_db_edited_bad_row_errors_without_fetching(frequency, params):
    kline = _FakeKline({"000300": _dead_bullish(5)})
    job_id = await _row(frequency=frequency, params=params)
    await run_job(job_id, JobRuntime(kline=kline, settings=get_settings()))
    runs, _ = await _runs(job_id)
    assert [r.status for r in runs] == ["error"]
    assert kline.calls == []


@pytest.mark.usefixtures("_setup")
async def test_a_single_code_fetch_failure_is_an_error():
    kline = _FakeKline(raise_on_fetch=RuntimeError("boom"))
    job_id = await _row()
    await run_job(job_id, JobRuntime(kline=kline, settings=get_settings()))
    runs, _ = await _runs(job_id)
    assert [r.status for r in runs] == ["error"]


@pytest.mark.usefixtures("_setup")
async def test_short_history_is_ok_and_records_the_verdict():
    frame = _frame([10.0, 10.5, 10.2], {-1: "bullish"})
    job_id = await _row(params={"fast": 20, "slow": 60})
    await run_job(job_id, JobRuntime(kline=_FakeKline({"000300": frame}), settings=get_settings()))
    runs, job = await _runs(job_id)
    assert [r.status for r in runs] == ["ok"]
    assert job.last_state == {
        "cross": None, "cross_bars": 0, "cross_observed": False, "candle": "bullish", "matched": False,
    }


@pytest.mark.usefixtures("_setup")
async def test_an_empty_frame_records_the_all_default_verdict():
    job_id = await _row(params={"fast": FAST, "slow": SLOW})
    await run_job(job_id, JobRuntime(kline=_FakeKline({"000300": pd.DataFrame()}), settings=get_settings()))
    runs, job = await _runs(job_id)
    assert [r.status for r in runs] == ["ok"]
    assert job.last_state == EMPTY_VERDICT


@pytest.mark.usefixtures("_setup")
async def test_a_single_code_hit_is_a_flat_payload():
    kline = _FakeKline({"000300": _dead_bullish(5)})
    out = await _run(kline, code="000300")
    hit = out["payload"]
    assert set(hit) == {
        "code", "type", "name", "market", "frequency", "fast", "slow", "lookback", "pattern",
        "cross_bars", "cross_days", "pct_change", "lookback_pct", "open", "close", "ma_fast", "ma_slow",
    }
    assert hit["code"] == "000300" and hit["market"] is None
    assert hit["cross_bars"] == 5 and hit["cross_days"] == 5.0
    assert out["state"]["matched"] is True
    assert kline.calls == [("fetch", "000300", "1d", _bars_needed(SLOW, 20, 5), None)]


@pytest.mark.usefixtures("_setup")
async def test_a_group_scan_aggregates_hits_in_universe_order():
    gid = await _seed_group(["510300", "510500", "159915"])
    kline = _FakeKline({"510300": _dead_bullish(5), "510500": _frame(_run_closes("dead", 5)), "159915": _dead_bullish(3)})
    out = await _run(kline, group_id=gid)
    assert out["state"] == {"scanned": 3, "matched_count": 2}
    assert [h["code"] for h in out["payload"]["matched"]] == ["510300", "159915"]
    assert [c[0] for c in kline.calls] == ["fetch_many"]


@pytest.mark.usefixtures("_setup")
async def test_a_failing_market_bucket_does_not_sink_the_others():
    futures_market = market_for("futures", "IF8888", None)
    assert futures_market
    kline = _FakeKline({"600519": _dead_bullish(5), "IF8888": _dead_bullish(5)}, fail_markets={futures_market})
    with structlog.testing.capture_logs() as cap:
        out = await _run(kline, codes=[["cn_stock", "600519"], ["futures", "IF8888"]])
    (failed,) = [e for e in cap if e["event"] == "ma_cross_candle.fetch_failed"]
    assert failed["market"] == futures_market and failed["frequency"] == "1d" and failed["count"] == 1
    assert failed["error"]
    assert out["state"] == {"scanned": 2, "matched_count": 1}
    assert [h["code"] for h in out["payload"]["matched"]] == ["600519"]
    many = [c for c in kline.calls if c[0] == "fetch_many"]
    assert len(many) == 2 and len(kline.calls) == 2
    assert sorted(c[1][0] for c in many) == ["600519", "IF8888"]


@pytest.mark.usefixtures("_setup")
async def test_a_futures_hit_records_its_market():
    kline = _FakeKline({"IF8888": _dead_bullish(5)})
    out = await _run(kline, codes=[["futures", "IF8888"]])
    (hit,) = out["payload"]["matched"]
    assert hit["market"] and hit["market"].startswith("cn_future")
    assert kline.calls[0][4] == {"IF8888": hit["market"]}


@pytest.mark.usefixtures("_setup")
async def test_one_bad_instrument_is_isolated():
    kline = _FakeKline({"510300": "not a frame", "510500": _dead_bullish(5)})
    with structlog.testing.capture_logs() as cap:
        out = await _run(kline, codes=[["etf", "510300"], ["etf", "510500"]])
    (failed,) = [e for e in cap if e["event"] == "ma_cross_candle.evaluate_failed"]
    assert failed["code"] == "510300" and "market" in failed and failed["error"]
    assert out["state"] == {"scanned": 2, "matched_count": 1}
    assert [h["code"] for h in out["payload"]["matched"]] == ["510500"]


@pytest.mark.usefixtures("_setup")
async def test_no_hit_is_a_null_payload():
    out = await _run(_FakeKline({"510300": _frame(_run_closes("dead", 5))}), codes=[["etf", "510300"]])
    assert out == {"state": {"scanned": 1, "matched_count": 0}, "payload": None}


# --- the shared kline cache -------------------------------------------------------


class _Backend:
    """``MarketDataProvider.fetch`` stand-in: serves ``frames`` until ``drop`` is set."""

    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self.frames = frames
        self.drop: set[str] = set()
        self.calls: list[tuple[list[str], int]] = []

    def fetch(self, codes, bars, freq, *, markets=None):
        self.calls.append((list(codes), bars))
        data = {c: self.frames[c] for c in codes if c in self.frames and c not in self.drop}
        return data, [c for c in codes if c not in data]


@pytest.mark.usefixtures("_setup")
async def test_a_prewarmed_entry_costs_no_extra_request():
    """End to end: the pre-warmer's 300-bar batch serves a clock-fired group run."""
    from app.core.database import async_session

    gid = await _seed_group(["510300"])
    async with async_session() as db:
        job = ScheduledJob(
            name="candle", job_name="ma_cross_candle", code=None, frequency="1d",
            trigger_kind="fixed_time", trigger_params={"time": "09:00:20"},
            params={"group_id": gid, "fast": FAST, "slow": SLOW}, channels=[], enabled=True,
        )
        db.add(job)
        await db.commit()
        job_id = job.id

    backend = _Backend({"510300": _dead_bullish(5, lead=295)})
    cache = KlineCache(provider=backend, ttl_seconds=65)
    await KlinePrewarmer(cache).run(now=datetime(2025, 1, 6, 9, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")))
    await run_job(job_id, JobRuntime(kline=cache, settings=get_settings()))

    assert backend.calls == [(["510300"], 300)]
    runs, row = await _runs(job_id)
    assert [r.status for r in runs] == ["ok"]
    assert row.last_state == {"scanned": 1, "matched_count": 1}


@pytest.mark.usefixtures("_setup")
@pytest.mark.parametrize(
    ("closes", "marks", "matched", "every_matched"),
    [
        ([100.0 - i * 0.1 for i in range(300)], {-1: "bullish"}, False, False),  # one state, whole frame
        (_run_closes("dead", 5, lead=295), {-1: "bullish"}, True, True),
        (_run_closes("dead", 5, lead=295), {_pos(2, 5): "bullish", -1: "bullish"}, False, True),
    ],
    ids=["unobserved", "observed", "first-suppressed"],
)
async def test_an_omitted_code_is_evaluated_on_the_older_cached_frame(closes, marks, matched, every_matched):
    """A deeper read (lookback=400 -> 401 bars) the backend drops falls back to the
    300-bar frame cached earlier; it is judged exactly like a fresh one."""
    backend = _Backend({"510300": _frame(closes, marks)})
    cache = KlineCache(provider=backend, ttl_seconds=65)
    await cache.warm(["510300"], "1d", 300)
    backend.drop = {"510300"}

    out = await _run(cache, codes=[["etf", "510300"]], lookback=400)
    assert backend.calls[-1][1] == 401
    assert (out["payload"] is not None) is matched
    if matched:
        assert out["payload"]["matched"][0]["lookback_pct"] is None  # 300 bars < 401

    every = await _run(cache, codes=[["etf", "510300"]], lookback=400, repeat="every")
    assert (every["payload"] is not None) is every_matched


@pytest.mark.usefixtures("_setup")
async def test_an_omitted_code_with_no_cache_entry_is_skipped():
    backend = _Backend({})
    out = await _run(KlineCache(provider=backend), code="510300")
    assert out == {"state": EMPTY_VERDICT, "payload": None}


def test_registration():
    spec = job_registry.get("ma_cross_candle")
    assert spec.name_template == "MA{fast}/{slow}{pattern}"
    assert spec.supports_group and not spec.requires_code
    assert {f.name for f in spec.params if f.required} == {
        "pattern", "fast", "slow", "hit_range", "repeat", "lookback",
    }
