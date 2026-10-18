"""Presets carry their default pool; no pool given → the preset's pool (Round 6, design D19)."""

from __future__ import annotations

from datetime import datetime, time

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.database import async_session
from app.crud.strategy import book_key, check_definition, create_strategy, update_strategy
from app.main import app
from app.models.strategy import Strategy, StrategyDay
from app.scheduler.strategies import StrategyRunner
from app.services.strategy.momentum import CostModel, MinHold, MomentumConfig, PoolEntry, get_preset, replay
from app.services.strategy.runtime import StrategySpec, evaluate, resolve_pool
from tests.momentum_helpers import FixedSignal, bars
from tests.strategy_helpers import (
    TODAY,
    FakeMarketData,
    daily_frames,
    ensure_user,
    fixed_clock,
    reset_strategy_tables,
    strategy_values,
)

DEFEND = ["518880", "159985", "513100", "159915", "511010"]
SEVEN = ["518880", "513100", "159915", "513030", "162719", "159985", "513520"]
client = TestClient(app)


@pytest.fixture(autouse=True)
async def _db():
    await reset_strategy_tables()
    yield


def preset_values(**overrides):
    values = strategy_values(**overrides)
    for key in ("pool_kind", "pool_codes"):
        if key not in overrides:
            values.pop(key)
    return values


def spec_of(data, sid=1) -> StrategySpec:
    return StrategySpec.from_definition(sid, data)


# --------------------------------------------------------------------------- validation / defaults


def test_omitted_or_null_pool_kind_means_preset():
    for values in (preset_values(), preset_values(pool_kind=None)):
        data = check_definition(values)
        assert (data["pool_kind"], data["pool_codes"], data["group_id"]) == ("preset", [], None)


async def test_update_null_pool_kind_switches_to_preset_and_omission_keeps_the_pool():
    user = await ensure_user("roundsix", "roundsixpw1234")
    async with async_session() as db:
        row = await create_strategy(db, strategy_values(), user_id=user.id)
        assert row.pool_kind == "list"
        row = await update_strategy(db, row, {"name": "renamed"}, user_id=user.id)
        assert row.pool_kind == "list", "an update that omits the pool keeps it (PUT is partial)"
        row = await update_strategy(db, row, {"pool_kind": None}, user_id=user.id)
        assert row.pool_kind == "preset" and row.pool_codes == []


def test_preset_change_is_a_reset_relevant_edit():
    a = check_definition(preset_values(preset="dual_slope20_26"))
    b = check_definition(preset_values(preset="dual_slope20_26_p2018"))
    assert book_key(a) != book_key(b)


# --------------------------------------------------------------------------- resolution and runs


async def test_preset_pool_resolves_in_source_order_with_catalog_names_and_labels():
    from app.crud.instrument import create_instrument
    from app.models.instrument import InstrumentType

    user = await ensure_user("roundsix", "roundsixpw1234")
    async with async_session() as db:
        await create_instrument(db, user.id, InstrumentType.ETF, "159915", "创业板ETF易方达")
        members = await resolve_pool(db, spec_of(check_definition(preset_values(preset="dual_slope_rsrs_defend"))))
    assert [m.code for m in members] == DEFEND, "source order is the tie-break order"
    names = {m.code: m.name for m in members}
    assert names["159915"] == "创业板ETF易方达" and names["511010"] == "国债", "catalog name, else the preset label"
    missing = next(m for m in members if m.code == "511010")
    assert (missing.type, missing.market) == ("etf", None), "not in the catalog: still an ETF on the default route"


# --------------------------------------------------------------------------- quote-chain name fill


def _quote_frame(names: dict[str, str]) -> pd.DataFrame:
    """A get_quote-shaped frame: indexed by the requested code, carrying ``name``."""
    return pd.DataFrame({"name": names, "price": {c: 1.0 for c in names}})


async def test_list_pool_fills_missing_names_off_the_quote_chain(monkeypatch):
    from sqlalchemy import select

    from app.models.instrument import Instrument
    from app.services.strategy import runtime

    user = await ensure_user("namefill", "namefillpw1234")
    async with async_session() as db:
        from app.crud.instrument import create_instrument
        from app.models.instrument import InstrumentType

        await create_instrument(db, user.id, InstrumentType.ETF, "159915", "创业板ETF易方达")
        # An empty-name catalog row: filled from the quote and written back.
        await create_instrument(db, user.id, InstrumentType.ETF, "518880", "")
        calls = []

        def fake_quote(codes, market=None, source=None):
            calls.append((list(codes), market, source))
            return _quote_frame({"511010": "国债ETF", "518880": "黄金ETF"})

        monkeypatch.setattr(runtime, "fetch_quote", fake_quote)
        values = preset_values(
            pool_kind="list",
            pool_codes=[{"type": "etf", "code": c} for c in ("159915", "518880", "511010")],
        )
        members = await resolve_pool(db, spec_of(check_definition(values)))

    names = {m.code: m.name for m in members}
    assert names["511010"] == "国债ETF", "catalog-missing code: named off the quote chain"
    assert names["159915"] == "创业板ETF易方达", "catalog name untouched"
    assert calls == [(["518880", "511010"], "cn_etf", None)], "only the unnamed codes, on the etf quote route"

    async with async_session() as db:
        row = (await db.execute(select(Instrument).where(Instrument.code == "518880"))).scalar_one()
        assert row.name == "黄金ETF", "the empty-name catalog row is written back"


async def test_quote_chain_failure_leaves_the_pool_untouched(monkeypatch):
    from sqlalchemy import select

    from app.models.instrument import Instrument, InstrumentType
    from app.services.strategy import runtime

    user = await ensure_user("namefail", "namefailpw1234")
    async with async_session() as db:
        from app.crud.instrument import create_instrument

        await create_instrument(db, user.id, InstrumentType.ETF, "518880", "")

        def boom(codes, market=None, source=None):
            raise RuntimeError("no backend")

        monkeypatch.setattr(runtime, "fetch_quote", boom)
        values = preset_values(
            pool_kind="list", pool_codes=[{"type": "etf", "code": c} for c in ("518880", "511010")]
        )
        members = await resolve_pool(db, spec_of(check_definition(values)))

    assert all(m.name == "" for m in members), "a failing quote chain keeps the empty names"
    async with async_session() as db:
        row = (await db.execute(select(Instrument).where(Instrument.code == "518880"))).scalar_one()
        assert row.name == "", "and writes nothing back"


async def test_hk_pool_names_route_through_tencent(monkeypatch):
    from app.services.strategy import runtime

    calls = []

    def fake_quote(codes, market=None, source=None):
        calls.append((list(codes), market, source))
        return _quote_frame({"00700": "腾讯控股"})

    monkeypatch.setattr(runtime, "fetch_quote", fake_quote)
    async with async_session() as db:
        values = preset_values(pool_kind="list", pool_codes=[{"type": "hk_stock", "code": "00700"}])
        members = await resolve_pool(db, spec_of(check_definition(values)))
    assert calls == [(["00700"], "hk_stock", "tencent")], "the hk/us quote is pinned to tencent"
    assert members[0].name == "腾讯控股" and members[0].market == "hk_stock"


def _frames_for(codes, seed=3):
    base = daily_frames(n=140, seed=seed)
    sample = list(base.values())
    return {c: sample[i % len(sample)] * (1 + 0.01 * i) for i, c in enumerate(codes)}


async def test_a_run_fetches_every_preset_member_including_catalog_misses():
    data = check_definition(preset_values(preset="dual_slope_rsrs_defend"))
    async with async_session() as db:
        members = await resolve_pool(db, spec_of(data))
    frames = _frames_for(DEFEND)
    market = FakeMarketData(frames)
    ev = evaluate(spec_of(data), members, market, trigger="manual",
                  clock=fixed_clock(datetime.combine(TODAY, time(15, 30))))
    assert market.daily_calls[0][0] == DEFEND
    assert ev.status == "ok" and list(ev.result.codes) == DEFEND


async def test_scheduler_runs_a_strategy_created_without_a_pool():
    user = await ensure_user("roundsix", "roundsixpw1234")
    async with async_session() as db:
        row = await create_strategy(db, preset_values(), user_id=user.id)
        sid = row.id
    market = FakeMarketData(_frames_for(SEVEN))
    runner = StrategyRunner(get_settings(), market_data=lambda: market,
                            clock=fixed_clock(datetime.combine(TODAY, time(15, 30))), sleep=lambda s: None)
    run_id = await runner.run(sid, "manual")
    async with async_session() as db:
        from app.models.strategy import StrategyRun

        run = await db.get(StrategyRun, run_id)
        assert run.status == "ok" and run.run_kind == "bootstrap"
        assert [m["code"] for m in run.result["pool"]] == SEVEN
        assert await db.get(Strategy, sid) is not None
        days = (await db.execute(StrategyDay.__table__.select().where(StrategyDay.strategy_id == sid))).all()
        assert days


def test_equal_scores_break_ties_by_pool_order():
    dates = pd.bdate_range("2026-10-05", periods=4)
    codes = ["513100", "518880"]  # pool order puts 513100 first
    scores = pd.DataFrame([[1.0, 1.0]] * 4, index=dates, columns=codes)
    config = MomentumConfig("t", "t", FixedSignal(scores), top_k=1, hold=MinHold(2, 0),
                            pool=tuple(PoolEntry("etf", c, c) for c in codes))
    frames = {c: bars([10.0] * 4, index=dates) for c in codes}
    result = replay(config, frames, codes, start_date=dates[1], capital=100_000.0, costs=CostModel(0, 0, 0, 100))
    assert result.days[0].decision.members == ("513100",)
    reversed_result = replay(config, frames, codes[::-1], start_date=dates[1], capital=100_000.0,
                             costs=CostModel(0, 0, 0, 100))
    assert reversed_result.days[0].decision.members == ("518880",)
    assert [e.code for e in get_preset("dual_slope20_26").pool] == SEVEN


# --------------------------------------------------------------------------- API


def _login():
    resp = client.post("/api/v1/auth/login", data={"username": "roundsixapi", "password": "roundsixapi1234"})
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def test_meta_exposes_each_presets_default_pool_with_names():
    await ensure_user("roundsixapi", "roundsixapi1234")
    meta = client.get("/api/v1/strategies/meta", headers=_login()).json()
    pools = {p["key"]: p["pool"] for p in meta["presets"]}
    assert [m["code"] for m in pools["dual_slope_rsrs_defend"]] == DEFEND
    assert [m["code"] for m in pools["dual_slope20_26_p2018"]] == SEVEN[:5]
    assert all(m["type"] == "etf" and m["name"] for pool in pools.values() for m in pool)
    assert meta["defaults"]["pool_kind"] == "preset"


async def test_api_create_without_a_pool_uses_the_preset_pool():
    await ensure_user("roundsixapi", "roundsixapi1234")
    body = preset_values()
    body["start_date"] = body["start_date"].isoformat()
    resp = client.post("/api/v1/strategies", headers=_login(), json=body)
    assert resp.status_code == 201, resp.text
    assert resp.json()["pool_kind"] == "preset" and resp.json()["pool_codes"] == []
    sid = resp.json()["id"]
    resp = client.put(f"/api/v1/strategies/{sid}", headers=_login(),
                      json={"pool_kind": "list", "pool_codes": [{"type": "etf", "code": c} for c in SEVEN[:3]]})
    assert resp.status_code == 200 and resp.json()["pool_kind"] == "list"
    resp = client.put(f"/api/v1/strategies/{sid}", headers=_login(), json={"pool_kind": None, "pool_codes": None})
    assert resp.status_code == 200 and resp.json()["pool_kind"] == "preset"
