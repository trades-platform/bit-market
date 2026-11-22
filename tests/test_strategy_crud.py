"""Strategy schema bootstrap, referential behaviour and save-time validation (tasks 3.1, 3.2)."""

from __future__ import annotations

import math
from datetime import date, time, timedelta

import pytest
from sqlalchemy import select, text

from app.crud.exceptions import ValidationError
from app.crud.strategy import FIELDS, check_definition, create_strategy, market_today, update_strategy
from tests.strategy_helpers import (
    at,
    ensure_user,
    insert_strategy,
    make_pool,
    reset_strategy_tables,
    strategy_values,
)


@pytest.fixture
async def _db():
    await reset_strategy_tables()


# --------------------------------------------------------------------------- 3.1 schema


async def test_init_db_creates_tables_and_restarting_keeps_rows(_db):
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


async def test_pool_in_use_is_kept_and_strategy_deletion_cascades_runs_but_keeps_alerts(_db):
    from app.core.database import async_session
    from app.crud.exceptions import ConflictError
    from app.crud.strategy_pool import delete_pool, get_pool
    from app.models.scheduled_job import Alert
    from app.models.strategy import Strategy, StrategyPoolMember, StrategyRun

    user = await ensure_user("crud-user")
    async with async_session() as db:
        strategy = await create_strategy(db, strategy_values(), user_id=user.id)
        sid, pool_id = strategy.id, strategy.pool_id
        db.add(StrategyRun(strategy_id=sid, trigger="manual", started_at=market_today_dt(), status="ok"))
        db.add(Alert(job_id=None, payload={"job_name": "momentum_strategy", "strategy_id": sid}))
        await db.commit()
        with pytest.raises(ConflictError, match="S1"):
            await delete_pool(db, await get_pool(db, pool_id))
        await db.delete(await db.get(Strategy, sid))
        await db.commit()
        assert (await db.execute(select(StrategyRun))).scalars().all() == []
        assert len((await db.execute(select(Alert))).scalars().all()) == 1
        await delete_pool(db, await get_pool(db, pool_id))
        assert await get_pool(db, pool_id) is None
        assert (await db.execute(select(StrategyPoolMember))).scalars().all() == []


# --------------------------------------------------------------------------- 3.2 validation


def _fails(field: str, **overrides):
    with pytest.raises(ValidationError) as err:
        check_definition(strategy_values(**overrides))
    assert str(err.value).startswith(field), str(err.value)
    return str(err.value)


def test_defaults():
    data = check_definition(strategy_values())
    assert (data["commission_rate"], data["min_commission"], data["slippage_rate"], data["lot_size"]) == (
        0.000085, 0.0, 0.001, 100)
    assert data["fill_price"] == "close" and data["signal_time"] == "close"
    assert data["alert_enabled"] is False and data["alert_mode"] == "every" and data["channels"] == ["db"]
    assert data["alert_params"] == {}
    assert data["enabled"] is True and data["trigger_kind"] == "fixed_time"


@pytest.mark.parametrize("field", ["name", "preset", "start_date", "initial_capital"])
def test_required(field):
    _fails(field, **{field: None})


def test_unknown_preset():
    assert "dual_slope20_26" in _fails("preset", preset="nope")


def _member_fails(members) -> str:
    from app.crud.strategy_pool import check_members

    with pytest.raises(ValidationError) as err:
        check_members(members)
    assert str(err.value).startswith("members"), str(err.value)
    return str(err.value)


def test_pool_member_rules():
    from app.crud.strategy_pool import check_members

    assert check_members([]) == []
    assert check_members([{"type": "etf", "code": " 510300 "}]) == [{"type": "etf", "code": "510300"}]
    _member_fails("510300")
    _member_fails([{"type": "nope", "code": "1"}])
    _member_fails([{"type": "etf", "code": "1" * 33}])
    msg = _member_fails([{"type": "etf", "code": "159915"}, {"type": "cn_stock", "code": "159915"}])
    assert "159915 (etf, cn_stock)" in msg


def test_pool_strategy_needs_an_id():
    _fails("pool_id", pool_id=None)
    _fails("pool_kind", pool_kind="list")
    _fails("pool_kind", pool_kind="group")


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
    _fails("trigger_params", trigger_params={"time": {}})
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
    assert check_definition(strategy_values(channels=[]))["channels"] == []


async def test_db_rules_name_uniqueness_pool_existence_and_size(_db):
    from sqlalchemy import delete

    from app.core.database import async_session
    from app.crud.strategy_pool import update_pool
    from app.models.strategy import StrategyPool, StrategyPoolMember

    owner = await ensure_user("owner-user")
    other = await ensure_user("other-user")
    small = await make_pool(["510300"], name="small")
    async with async_session() as db:
        await create_strategy(db, strategy_values(), user_id=owner.id)
        with pytest.raises(ValidationError, match="^name"):
            await create_strategy(db, strategy_values(), user_id=owner.id)
        with pytest.raises(ValidationError, match="^pool_id"):
            await create_strategy(db, strategy_values(name="S2", pool_id=small + 1000), user_id=owner.id)
        with pytest.raises(ValidationError, match="^pool_id") as err:
            await create_strategy(db, strategy_values(name="S2", preset="dual_slope_rsrs_top2", pool_id=small),
                                  user_id=owner.id)
        msg = str(err.value)
        assert "top_k = 2" in msg and "small" in msg
        # Pools are global: another user may run a strategy on any pool and edit it.
        mine = await create_strategy(db, strategy_values(name="S3"), user_id=owner.id)
        updated = await update_strategy(db, mine, {"initial_capital": 5e5}, user_id=other.id)
        assert updated.initial_capital == 5e5
        two = await make_pool(["510300", "159915"], name="two")
        top2 = await create_strategy(db, strategy_values(name="T2", preset="dual_slope_rsrs_top2", pool_id=two),
                                     user_id=owner.id)
        # A pool in use cannot be edited below what its strategies need (top_k, at least one)...
        with pytest.raises(ValidationError, match="^members.*T2.*2 只"):
            await update_pool(db, await db.get(StrategyPool, two), {"members": [{"type": "etf", "code": "510300"}]})
        with pytest.raises(ValidationError, match="^members.*S3"):
            await update_pool(db, await db.get(StrategyPool, mine.pool_id), {"members": []})
        # ...but one shrunk behind the API (a DB edit) does not block unrelated edits of the strategy.
        await db.execute(delete(StrategyPoolMember).where(StrategyPoolMember.pool_id == two,
                                                          StrategyPoolMember.code == "159915"))
        await db.commit()
        updated = await update_strategy(db, top2, {"name": "T2b"}, user_id=other.id)
        assert updated.name == "T2b"
        with pytest.raises(ValidationError, match="^pool_id.*top_k = 2"):
            await update_strategy(db, updated, {"pool_id": small}, user_id=other.id)


async def test_pool_name_conflicts_are_409s_even_when_the_check_races(_db, monkeypatch):
    from app.core.database import async_session
    from app.crud import strategy_pool as pools
    from app.crud.exceptions import ConflictError

    await make_pool(["510300"], name="taken")
    other = await make_pool(["510300"], name="other")
    async with async_session() as db:
        with pytest.raises(ConflictError):
            await pools.update_pool(db, await pools.get_pool(db, other), {"name": "taken"})

        async def never_taken(*_a, **_k):
            return False

        monkeypatch.setattr(pools, "_name_taken", never_taken)
        with pytest.raises(ConflictError, match="taken"):
            await pools.update_pool(db, await pools.get_pool(db, other), {"name": "taken"})
        with pytest.raises(ConflictError, match="taken"):
            await pools.create_pool(db, {"name": "taken", "members": []}, user_id=None)


# --------------------------------------------------------------------------- review B1 #8


@pytest.mark.parametrize(
    "field,value",
    [
        pytest.param(field, value, id=f"{field}-{type(value).__name__}")
        for field in FIELDS
        for value in ({}, [1, 2], 1.5, True)
        if (field, type(value)) not in {
            ("alert_params", dict), ("alert_enabled", bool), ("enabled", bool),
            ("initial_capital", float), ("min_commission", float),
        }
    ] + [
        pytest.param("pool_id", "510300", id="pool_id-numeric-string"),
    ],
)
def test_wrong_json_types_are_field_errors_never_crashes(field, value):
    with pytest.raises(ValidationError) as error:
        check_definition(strategy_values(**{field: value}))
    message = str(error.value)
    assert message.split(":")[0].split(".")[0] == field, message


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, None), ("   ", None), (" 实盘 ", "实盘"), ("😀" * 64, "😀" * 64),
        ("\ufeff 主力\u3000", "主力"), ("\ufeff", None), ("主\ufeff力", "主\ufeff力"),
        ("😀" * 65, ValidationError), ("\n", ValidationError), ("主力\t", ValidationError),
        ("a\x7fb", ValidationError), ("a\ud800b", ValidationError),
    ],
    ids=repr,
)
def test_category_is_checked_raw_then_trimmed_then_measured(value, expected):
    if expected is ValidationError:
        with pytest.raises(ValidationError, match=r"^category"):
            check_definition(strategy_values(category=value))
    else:
        assert check_definition(strategy_values(category=value))["category"] == expected


@pytest.mark.parametrize("key", ["type", "code"])
@pytest.mark.parametrize("value", [{}, 1], ids=repr)
def test_wrong_pool_entry_types_are_member_errors(key, value):
    entry = {"type": "etf", "code": "510300", key: value}
    _member_fails([entry, {"type": "etf", "code": "510500"}])


# --------------------------------------------------------------------------- review B1 #4


async def test_out_of_order_run_now_commits_keep_the_latest_stamp(_db, monkeypatch):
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


async def test_sequential_run_now_requests_advance_the_stamp(_db, monkeypatch):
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


# --------------------------------------------------------------------------- legacy pools


async def test_legacy_group_and_list_strategies_migrate_to_pools_keeping_their_days(_db):
    from app.core.database import async_session
    from app.crud.group import add_instrument_to_group, create_group
    from app.crud.instrument import create_instrument
    from app.crud.strategy import book_key
    from app.crud.strategy_pool import migrate_legacy_pools, pool_members
    from app.models.instrument import InstrumentType
    from app.models.strategy import Strategy, StrategyDay, StrategyPool

    user = await ensure_user("legacy-user")
    preset_id = await insert_strategy(name="P", pool_kind="preset")
    await make_pool([], name="L")  # the list strategy's name is taken: its pool gets a suffix
    async with async_session() as db:
        group = await create_group(db, user.id, "g", InstrumentType.ETF)
        for code in ("518880", "159915"):
            inst = await create_instrument(db, user.id, InstrumentType.ETF, code, f"N{code}")
            await add_instrument_to_group(db, user.id, group, inst.id)
        base = {k: v for k, v in check_definition(strategy_values(pool_kind="preset")).items() if k != "name"}
        rows = {
            "L": Strategy(**base | {"pool_kind": "list", "pool_codes": [{"type": "etf", "code": "510300"},
                                                                       {"type": "etf", "code": "159915"}]},
                          name="L"),
            "G": Strategy(**base | {"pool_kind": "group", "group_id": group.id}, name="G"),
        }
        db.add_all(rows.values())
        await db.flush()
        old_keys = {name: book_key(row) for name, row in rows.items()}
        old_keys["P"] = book_key(await db.get(Strategy, preset_id))
        for sid in (rows["L"].id, rows["G"].id, preset_id):
            name = next(n for n, r in rows.items() if r.id == sid) if sid != preset_id else "P"
            db.add(StrategyDay(strategy_id=sid, date=date(2026, 1, 5), book_key=old_keys[name], nav=1.0,
                               portfolio_value=1.0, cash=1.0, state={}, view={}))
        await db.commit()
        ids = {name: row.id for name, row in rows.items()} | {"P": preset_id}

    assert await migrate_legacy_pools(async_session) == 2
    assert await migrate_legacy_pools(async_session) == 0, "idempotent"
    async with async_session() as db:
        for name, members in (("L", [("etf", "510300"), ("etf", "159915")]),
                              ("G", [("etf", "159915"), ("etf", "518880")])):
            row = await db.get(Strategy, ids[name])
            assert (row.pool_kind, row.group_id, row.pool_codes) == ("pool", None, [])
            assert await pool_members(db, row.pool_id) == members
            day = await db.scalar(select(StrategyDay).where(StrategyDay.strategy_id == row.id))
            assert day.book_key == book_key(row) != old_keys[name], "the account is kept under the new key"
        assert (await db.get(StrategyPool, (await db.get(Strategy, ids["L"])).pool_id)).name == "L (2)"
        preset_day = await db.scalar(select(StrategyDay).where(StrategyDay.strategy_id == ids["P"]))
        assert preset_day.book_key == old_keys["P"] == book_key(await db.get(Strategy, ids["P"]))


async def test_migration_drops_malformed_entries_and_never_blocks_startup(_db, monkeypatch):
    from app.core.database import async_session
    from app.crud import strategy_pool as pools
    from app.models.strategy import Strategy

    base = {k: v for k, v in check_definition(strategy_values(pool_kind="preset")).items() if k != "name"}
    async with async_session() as db:
        dirty = Strategy(**base | {"pool_kind": "list", "pool_codes": [
            {"type": "etf", "code": " 510300 "}, "159915", {"type": "nope", "code": "1"}, {"code": "2"}]},
            name="x" * 255)
        broken = Strategy(**base | {"pool_kind": "list", "pool_codes": "510300"}, name="broken")
        db.add_all([dirty, broken])
        await db.commit()
        ids = (dirty.id, broken.id)

    real = pools._migrate_one

    async def failing_for_broken(db, sid):
        if sid == ids[1]:
            raise RuntimeError("boom")
        return await real(db, sid)

    monkeypatch.setattr(pools, "_migrate_one", failing_for_broken)
    assert await pools.migrate_legacy_pools(async_session) == 1, "one bad row is skipped, not raised"
    async with async_session() as db:
        row = await db.get(Strategy, ids[0])
        assert row.pool_kind == "pool" and await pools.pool_members(db, row.pool_id) == [("etf", "510300")]
        assert (await pools.get_pool(db, row.pool_id)).name == "x" * 255, "a free full-length name is kept"
        assert (await db.get(Strategy, ids[1])).pool_kind == "list"
    monkeypatch.setattr(pools, "_migrate_one", real)
    assert await pools.migrate_legacy_pools(async_session) == 1, "an unparseable list migrates to an empty pool"


def test_book_key_ignores_stale_legacy_fields_of_current_kinds():
    from types import SimpleNamespace

    from app.crud.strategy import FIELDS, book_key

    data = check_definition(strategy_values())
    row = SimpleNamespace(**{f: data[f] for f in FIELDS}, group_id=7, pool_codes=[{"type": "etf", "code": "1"}])
    assert book_key(row) == book_key(data)
    legacy = SimpleNamespace(**vars(row) | {"pool_kind": "list", "pool_id": None})
    assert book_key(legacy) != book_key(vars(legacy) | {"pool_codes": []})
