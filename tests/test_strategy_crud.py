"""Strategy schema bootstrap, referential behaviour and save-time validation (tasks 3.1, 3.2)."""

from __future__ import annotations

import math
from datetime import date, time, timedelta

import pytest
from sqlalchemy import select, text

from app.crud.exceptions import ValidationError
from app.crud.strategy import FIELDS, check_definition, create_strategy, market_today, update_strategy
from tests.strategy_helpers import at, ensure_user, insert_strategy, reset_strategy_tables, strategy_values


@pytest.fixture(autouse=True)
async def _db():
    await reset_strategy_tables()
    yield


# --------------------------------------------------------------------------- 3.1 schema


async def test_init_db_creates_tables_and_restarting_keeps_rows():
    from app.core.database import async_session, init_db
    from app.models.strategy import StrategyRun

    sid = await insert_strategy()
    async with async_session() as db:
        db.add(StrategyRun(strategy_id=sid, trigger="manual", started_at=market_today_dt(), status="ok"))
        await db.commit()
        tables = {r[0] for r in (await db.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))).all()}
    assert {"strategies", "strategy_runs"} <= tables
    await init_db()
    await init_db()
    async with async_session() as db:
        from app.models.strategy import Strategy

        assert (await db.get(Strategy, sid)).name == "S1"
        assert len((await db.execute(select(StrategyRun))).scalars().all()) == 1


def market_today_dt():
    return at(7, 0)


async def test_group_deletion_sets_null_and_strategy_deletion_cascades_runs_but_keeps_alerts():
    from app.core.database import async_session
    from app.crud.group import create_group
    from app.models.instrument import Group, InstrumentType
    from app.models.scheduled_job import Alert
    from app.models.strategy import Strategy, StrategyRun

    user = await ensure_user("crud-user")
    async with async_session() as db:
        group = await create_group(db, user.id, "g", InstrumentType.ETF)
        group_id = group.id
        strategy = await create_strategy(db, strategy_values(pool_kind="group", group_id=group_id, pool_codes=[]),
                                         user_id=user.id)
        sid = strategy.id
        db.add(StrategyRun(strategy_id=sid, trigger="manual", started_at=market_today_dt(), status="ok"))
        db.add(Alert(job_id=None, payload={"job_name": "momentum_strategy", "strategy_id": sid}))
        await db.commit()
        await db.delete(await db.get(Group, group_id))
        await db.commit()
        db.expire_all()
        refreshed = await db.get(Strategy, sid)
        assert refreshed is not None and refreshed.group_id is None
        await db.delete(refreshed)
        await db.commit()
        assert (await db.execute(select(StrategyRun))).scalars().all() == []
        assert len((await db.execute(select(Alert))).scalars().all()) == 1


# --------------------------------------------------------------------------- 3.2 validation


def _fails(field: str, **overrides):
    with pytest.raises(ValidationError) as err:
        check_definition(strategy_values(**overrides))
    assert str(err.value).startswith(field), str(err.value)
    return str(err.value)


def test_defaults():
    data = check_definition(strategy_values())
    assert (data["commission_rate"], data["min_commission"], data["slippage_rate"], data["lot_size"]) == (
        0.00015, 0.0, 0.001, 100)
    assert data["fill_price"] == "close" and data["signal_time"] == "close"
    assert data["alert_enabled"] is False and data["alert_mode"] == "every" and data["channels"] == ["db"]
    assert data["enabled"] is True and data["trigger_kind"] == "fixed_time"


@pytest.mark.parametrize("field", ["name", "preset", "start_date", "initial_capital"])
def test_required(field):
    _fails(field, **{field: None})


def test_unknown_preset():
    assert "dual_slope20_26" in _fails("preset", preset="nope")


def test_list_pool_rules():
    _fails("pool_codes", pool_codes=[])
    _fails("pool_codes", pool_codes=[{"type": "nope", "code": "1"}])
    msg = _fails("pool_codes", pool_codes=[{"type": "etf", "code": "159915"}, {"type": "cn_stock", "code": "159915"}])
    assert "159915 (etf, cn_stock)" in msg
    msg = _fails("pool_codes", preset="dual_slope_rsrs_top2", pool_codes=[{"type": "etf", "code": "1"}])
    assert "top_k = 2" in msg


def test_group_pool_needs_an_id():
    _fails("group_id", pool_kind="group", group_id=None, pool_codes=[])


def test_start_date_not_in_future():
    _fails("start_date", start_date=market_today() + timedelta(days=1))
    _fails("start_date", start_date="2026-13-40")


@pytest.mark.parametrize("field, value", [
    ("initial_capital", 0), ("initial_capital", math.inf), ("commission_rate", 1.0), ("slippage_rate", -0.1),
    ("min_commission", -1.0), ("min_commission", math.inf), ("min_commission", math.nan), ("lot_size", 0),
    ("lot_size", 1.5), ("fill_price", "vwap"),
])
def test_costs_and_fill(field, value):
    _fails(field, **{field: value})


@pytest.mark.parametrize("label", ["12:15", "15:00", "09:30", "9:31", "x"])
def test_signal_time(label):
    _fails("signal_time", signal_time=label, trigger_params={"time": "14:50:20"})


def test_trigger_kind_and_params():
    _fails("trigger_kind", trigger_kind="windowed")
    _fails("trigger_params", trigger_params={"days": "weekdays"})
    msg = _fails("trigger_params.tz", trigger_params={"time": "15:30:00", "tz": "UTC"})
    assert "Asia/Shanghai" in msg
    check_definition(strategy_values(trigger_params={"time": "15:30:00", "tz": "Asia/Shanghai"}))


def test_close_signal_must_run_after_the_close():
    msg = _fails("trigger_params.time", trigger_params={"time": "14:50:00"})
    assert "15:00" in msg
    check_definition(strategy_values(trigger_params={"time": "15:00:00"}))


def test_cutoff_window():
    ok = {"signal_time": "14:50"}
    check_definition(strategy_values(**ok, trigger_params={"time": "14:50:00"}))
    check_definition(strategy_values(**ok, trigger_params={"time": "14:54:59"}))
    msg = _fails("trigger_params.time", **ok, trigger_params={"time": "15:30:00"})
    assert "14:50:00-14:54:59" in msg
    _fails("trigger_params.time", **ok, trigger_params={"time": "14:49:59"})


def test_cutoff_1459_is_capped_before_the_close():
    late = {"signal_time": "14:59"}
    check_definition(strategy_values(**late, trigger_params={"time": "14:59:59"}))
    assert "14:59:00-14:59:59" in _fails("trigger_params.time", **late, trigger_params={"time": "15:00:00"})
    _fails("trigger_params.time", **late, trigger_params={"time": "15:01:00"})


def test_alert_settings():
    _fails("channels", channels=["pigeon"])
    _fails("alert_mode", alert_mode="sometimes")
    _fails("alert_params", alert_params={"webhook": "x"})
    _fails("alert_params.email_to", alert_params={"email_to": 3})
    data = check_definition(strategy_values(alert_params={"email_config": "ops", "email_to": ["a@x", "b@x"]}))
    assert data["alert_params"] == {"email_config": "ops", "email_to": ["a@x", "b@x"]}


async def test_db_rules_name_uniqueness_and_group_ownership():
    from app.core.database import async_session
    from app.crud.group import create_group
    from app.models.instrument import InstrumentType

    owner = await ensure_user("owner-user")
    other = await ensure_user("other-user")
    async with async_session() as db:
        group = await create_group(db, owner.id, "mine", InstrumentType.ETF)
        await create_strategy(db, strategy_values(), user_id=owner.id)
        with pytest.raises(ValidationError, match="^name"):
            await create_strategy(db, strategy_values(), user_id=owner.id)
        with pytest.raises(ValidationError, match="^group_id"):
            await create_strategy(db, strategy_values(name="S2", pool_kind="group", group_id=group.id, pool_codes=[]),
                                  user_id=other.id)
        mine = await create_strategy(db, strategy_values(name="S3", pool_kind="group", group_id=group.id,
                                                         pool_codes=[]), user_id=owner.id)
        # Another user may edit a global strategy as long as the pool is left alone...
        updated = await update_strategy(db, mine, {"initial_capital": 5e5}, user_id=other.id)
        assert updated.initial_capital == 5e5
        # ...but cannot point it at a group they do not own.
        g2 = await create_group(db, owner.id, "second", InstrumentType.ETF)
        with pytest.raises(ValidationError, match="^group_id"):
            await update_strategy(db, mine, {"group_id": g2.id}, user_id=other.id)


# --------------------------------------------------------------------------- review B1 #8


_WRONG_TYPES = ({}, {"a": 1}, [], [1, 2], 1.5, True)


@pytest.mark.parametrize("field", [f for f in FIELDS if f != "group_id"])
@pytest.mark.parametrize("value", _WRONG_TYPES, ids=repr)
def test_wrong_json_types_are_field_errors_never_crashes(field, value):
    try:
        check_definition(strategy_values(**{field: value}))
    except ValidationError as exc:
        assert str(exc).split(":")[0].split(".")[0] == field, str(exc)


@pytest.mark.parametrize("key", ["type", "code"])
@pytest.mark.parametrize("value", [{}, [], 1, None], ids=repr)
def test_wrong_pool_entry_types_are_pool_code_errors(key, value):
    entry = {"type": "etf", "code": "510300", key: value}
    _fails("pool_codes", pool_codes=[entry, {"type": "etf", "code": "510500"}])


@pytest.mark.parametrize("field", ["preset", "pool_kind", "fill_price", "signal_time", "alert_mode", "trigger_kind"])
def test_object_where_a_string_is_required(field):
    _fails(field, **{field: {}})
    _fails(field, **{field: ["x"]})


# --------------------------------------------------------------------------- review B1 #4


async def test_out_of_order_run_now_commits_keep_the_latest_stamp(monkeypatch):
    from datetime import datetime

    from app.core.database import async_session
    from app.crud import strategy as crud
    from app.models.strategy import Strategy

    sid = await insert_strategy()
    base = datetime.combine(date(2026, 10, 16), time(4, 0))
    early, late = base + timedelta(microseconds=1), base + timedelta(microseconds=2)
    async with async_session() as first, async_session() as second:
        row_first = await first.get(Strategy, sid)  # loaded before either request
        row_second = await second.get(Strategy, sid)
        assert row_first.run_requested_at is None and row_second.run_requested_at is None
        monkeypatch.setattr(crud, "_utcnow", lambda: late)
        assert await crud.request_run(second, row_second) == late
        monkeypatch.setattr(crud, "_utcnow", lambda: early)  # the earlier request commits last
        assert await crud.request_run(first, row_first) == late
        assert row_first.run_requested_at == late
    async with async_session() as db:
        assert (await db.get(Strategy, sid)).run_requested_at == late


async def test_sequential_run_now_requests_advance_the_stamp(monkeypatch):
    from datetime import datetime

    from app.core.database import async_session
    from app.crud import strategy as crud
    from app.models.strategy import Strategy

    sid = await insert_strategy()
    stamps = [datetime.combine(date(2026, 10, 16), time(4, 0, s)) for s in (1, 2)]
    async with async_session() as db:
        row = await db.get(Strategy, sid)
        for stamp in stamps:
            monkeypatch.setattr(crud, "_utcnow", lambda stamp=stamp: stamp)
            assert await crud.request_run(db, row) == stamp
    async with async_session() as db:
        assert (await db.get(Strategy, sid)).run_requested_at == stamps[-1]
