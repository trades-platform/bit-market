"""POST /strategies/pool-names: display names for the pool editor (read-only, bounded, per user)."""

from __future__ import annotations

import asyncio
import threading
import time

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.database import async_session
from app.crud.instrument import create_instrument
from app.crud.strategy import check_definition
from app.main import app
from app.models.instrument import Instrument, InstrumentType
from app.services.strategy import runtime
from app.services.strategy.runtime import StrategySpec, resolve_pool
from tests.strategy_helpers import ensure_user, reset_strategy_tables, strategy_values

client = TestClient(app)
USER = ("poolnames", "poolnamespw1234")
OTHER = ("poolnames2", "poolnames2pw1234")
URL = "/api/v1/strategies/pool-names"


@pytest.fixture(autouse=True)
async def _db():
    await reset_strategy_tables()
    async with async_session() as db:
        for code in ("159901", "518881", "510300", "588889", "588890", "513520"):
            for row in (await db.execute(select(Instrument).where(Instrument.code == code))).scalars():
                await db.delete(row)
        await db.commit()
    yield


async def _token(creds) -> dict:
    from app.crud.pat import create_pat

    user = await ensure_user(*creds)
    async with async_session() as db:
        _, raw = await create_pat(db, user.id, "ro", scope="read")
    return {"Authorization": f"Bearer {raw}"}


@pytest.fixture
async def read_token() -> dict:
    return await _token(USER)


def _entries(*pairs: tuple[str, str]) -> dict:
    return {"entries": [{"type": t, "code": c} for t, c in pairs]}


def _quote_frame(names: dict[str, str]) -> pd.DataFrame:
    return pd.DataFrame({"name": names, "price": {c: 1.0 for c in names}}) if names else pd.DataFrame()


def _free_slots() -> int:
    slots = runtime._POOL_NAME_QUOTE_SLOTS
    taken = [slots.acquire(blocking=False) for _ in range(2)]
    for ok in taken:
        if ok:
            slots.release()
    return sum(taken)


def test_needs_credentials():
    assert client.post(URL, json=_entries(("etf", "510300"))).status_code == 401


async def test_names_come_from_catalog_then_preset_label_then_quote(read_token, monkeypatch):
    user = await ensure_user(*USER)
    async with async_session() as db:
        await create_instrument(db, user.id, InstrumentType.ETF, "159901", "深100ETF目录名")
    calls = []

    def fake_quote(codes, market=None, source=None):
        calls.append((list(codes), market, source))
        return _quote_frame({"512170": "医疗ETF"} if market == "cn_etf" else {"600036": "招商银行"})

    monkeypatch.setattr(runtime, "fetch_quote", fake_quote)
    resp = client.post(
        URL,
        headers=read_token,  # a read-scoped token is enough: nothing is written
        json=_entries(("etf", "159901"), ("etf", "511010"), ("etf", "512170"), ("cn_stock", "600000"),
                      ("cn_stock", "600036"), ("futures", "RB2501"), ("etf", "512170")),
    )
    assert resp.status_code == 200
    assert resp.json()["entries"] == [
        {"type": "etf", "code": "159901", "name": "深100ETF目录名", "status": "ok"},
        {"type": "etf", "code": "511010", "name": "国债", "status": "ok"},
        {"type": "etf", "code": "512170", "name": "医疗ETF", "status": "ok"},
        {"type": "cn_stock", "code": "600000", "name": None, "status": "not_found"},
        {"type": "cn_stock", "code": "600036", "name": "招商银行", "status": "ok"},
        {"type": "futures", "code": "RB2501", "name": None, "status": "not_found"},
        {"type": "etf", "code": "512170", "name": "医疗ETF", "status": "ok"},
    ], "in request order; a code nothing names is not_found (futures are never quoted)"
    assert sorted(calls) == [(["512170"], "cn_etf", None), (["600000", "600036"], "cn_stock", None)], (
        "one quote batch per route, only for unnamed codes, each code once"
    )


async def test_the_catalog_read_is_the_callers_own(monkeypatch):
    a, b = await ensure_user(*USER), await ensure_user(*OTHER)
    async with async_session() as db:
        await create_instrument(db, a.id, InstrumentType.ETF, "510300", "A 的备注名")
        await create_instrument(db, b.id, InstrumentType.ETF, "510300", "B 的备注名")
        await create_instrument(db, b.id, InstrumentType.ETF, "588889", "B 私有组合备注")
    monkeypatch.setattr(runtime, "fetch_quote", lambda codes, market=None, source=None: _quote_frame({}))
    as_a = client.post(URL, headers=await _token(USER), json=_entries(("etf", "510300"), ("etf", "588889")))
    as_b = client.post(URL, headers=await _token(OTHER), json=_entries(("etf", "510300"), ("etf", "588889")))
    assert [e["name"] for e in as_a.json()["entries"]] == ["A 的备注名", None], (
        "A sees its own name and never B's private one"
    )
    assert [e["name"] for e in as_b.json()["entries"]] == ["B 的备注名", "B 私有组合备注"]


async def test_a_run_still_reads_the_whole_catalog(monkeypatch):
    """The editor's per-user read does not change runs: strategies are global."""
    a = await ensure_user(*USER)
    async with async_session() as db:
        await create_instrument(db, a.id, InstrumentType.ETF, "588890", "A 录入的名字")
    monkeypatch.setattr(runtime, "fetch_quote", lambda codes, market=None, source=None: _quote_frame({}))
    values = strategy_values(pool_kind="list", pool_codes=[{"type": "etf", "code": "588890"}])
    async with async_session() as db:
        members = await resolve_pool(db, StrategySpec.from_definition(1, check_definition(values)))
    assert members[0].name == "A 录入的名字"


async def test_quote_failure_is_unavailable_and_writes_nothing(read_token, monkeypatch):
    user = await ensure_user(*USER)
    async with async_session() as db:
        await create_instrument(db, user.id, InstrumentType.ETF, "518881", "")

    def boom(codes, market=None, source=None):
        raise RuntimeError("no backend")

    monkeypatch.setattr(runtime, "fetch_quote", boom)
    resp = client.post(URL, headers=read_token, json=_entries(("etf", "518881")))
    assert resp.status_code == 200
    assert resp.json()["entries"] == [{"type": "etf", "code": "518881", "name": None, "status": "unavailable"}]
    async with async_session() as db:
        row = (await db.execute(select(Instrument).where(Instrument.code == "518881"))).scalar_one()
    assert row.name == "", "unlike a run, the editor lookup never backfills the catalog"


async def test_a_failing_route_only_marks_its_own_codes_unavailable(read_token, monkeypatch):
    def quote(codes, market=None, source=None):
        if market == "hk_stock":
            raise RuntimeError("tencent down")
        return _quote_frame({"512170": "医疗ETF"})

    monkeypatch.setattr(runtime, "fetch_quote", quote)
    resp = client.post(URL, headers=read_token, json=_entries(("etf", "512170"), ("etf", "512171"), ("hk_stock", "00700")))
    assert [e["status"] for e in resp.json()["entries"]] == ["ok", "not_found", "unavailable"]


async def test_a_quote_that_answers_for_none_of_its_codes_is_unavailable(read_token, monkeypatch):
    """core_data's batch quote swallows backend errors and returns an empty frame: that must stay
    retryable, not become a permanent not_found. Only a code missing beside answered ones is."""
    import warnings

    from core_data import api as core_api

    class FailingBackend:
        name = "tencent"
        supported_operations = frozenset({"quote"})

        def supported_domains(self):
            return pd.DataFrame({"domain": ["us_stock", "hk_stock", "cn_etf", "cn_stock"], "description": ["x"] * 4})

        def get_quotes(self, codes, *, domain=None):
            raise TimeoutError("simulated upstream connect timeout")

        def get_quote(self, code, *, domain=None):
            raise TimeoutError("simulated upstream connect timeout")

    monkeypatch.setattr(core_api.BackendRegistry, "get", classmethod(lambda cls, name: FailingBackend()))
    monkeypatch.setattr(runtime, "fetch_quote", core_api.get_quote)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        resp = client.post(URL, headers=read_token, json=_entries(("us_stock", "MSFT"), ("hk_stock", "00701")))
    assert [e["status"] for e in resp.json()["entries"]] == ["unavailable", "unavailable"]

    monkeypatch.setattr(runtime, "fetch_quote", lambda codes, market=None, source=None: _quote_frame({}))
    resp = client.post(URL, headers=read_token, json=_entries(("cn_stock", "600000")))
    assert resp.json()["entries"][0]["status"] == "unavailable", "an empty frame for a single typed code too"

    monkeypatch.setattr(
        runtime, "fetch_quote", lambda codes, market=None, source=None: _quote_frame({"600036": "招商银行"})
    )
    resp = client.post(URL, headers=read_token, json=_entries(("cn_stock", "600000"), ("cn_stock", "600036")))
    assert [e["status"] for e in resp.json()["entries"]] == ["not_found", "ok"]


async def test_meta_names_the_preset_pool_from_the_callers_catalog_only(monkeypatch):
    """The editor shows meta's preset-pool names as the caller's own, so they come from the caller's
    catalog (else the preset label) -- never another user's note. A run still reads everyone's."""
    a, b = await ensure_user(*USER), await ensure_user(*OTHER)
    async with async_session() as db:
        await create_instrument(db, b.id, InstrumentType.ETF, "513520", "B 的私有日经备注")
    monkeypatch.setattr(runtime, "fetch_quote", lambda codes, market=None, source=None: _quote_frame({}))

    def nikkei(headers) -> str:
        meta = client.get("/api/v1/strategies/meta", headers=headers).json()
        pool = next(p["pool"] for p in meta["presets"] if p["key"] == "dual_slope20_26")
        return next(m["name"] for m in pool if m["code"] == "513520")

    assert nikkei(await _token(USER)) == "日经", "A gets the preset label, not B's note"
    assert nikkei(await _token(OTHER)) == "B 的私有日经备注"
    async with async_session() as db:
        await create_instrument(db, a.id, InstrumentType.ETF, "513520", "A 的日经")
    assert nikkei(await _token(USER)) == "A 的日经"

    async with async_session() as db:
        await db.execute(Instrument.__table__.delete().where(Instrument.user_id == a.id, Instrument.code == "513520"))
        await db.commit()
        values = check_definition(strategy_values(pool_kind=None, pool_codes=None) | {"pool_kind": "preset"})
        members = await resolve_pool(db, StrategySpec.from_definition(1, values))
        assert {m.code: m.name for m in members}["513520"] == "B 的私有日经备注", "a run reads the whole catalog"
        global_pool = await runtime.preset_pool_members(db, "dual_slope20_26")
        assert {m.code: m.name for m in global_pool}["513520"] == "B 的私有日经备注"


async def test_a_slow_quote_is_abandoned_and_its_slot_freed_when_it_ends(monkeypatch):
    # Called directly: TestClient's per-request loop waits for executor threads on teardown,
    # which uvicorn's long-lived loop does not.
    user = await ensure_user(*USER)
    finished = threading.Event()

    def slow(codes, market=None, source=None):
        time.sleep(0.6)
        finished.set()
        return _quote_frame({"588001": "迟到的名字"})

    monkeypatch.setattr(runtime, "fetch_quote", slow)
    monkeypatch.setattr(runtime, "POOL_NAMES_QUOTE_TIMEOUT", 0.1)
    started = time.perf_counter()
    async with async_session() as db:
        rows = await runtime.pool_entry_names(db, [("etf", "588001")], user_id=user.id)
    assert time.perf_counter() - started < 0.5, "the lookup does not wait for the quote"
    assert rows == [("etf", "588001", None, "unavailable")], "a timeout is unavailable, not not_found"
    assert _free_slots() == 1, "the abandoned call still holds its slot while it runs"
    assert await asyncio.to_thread(finished.wait, 2)
    await asyncio.sleep(0.05)
    assert _free_slots() == 2, "and gives it back once the call has ended"


async def test_busy_slots_skip_the_quote_instead_of_queueing(read_token, monkeypatch):
    calls = []
    monkeypatch.setattr(runtime, "fetch_quote", lambda codes, market=None, source=None: calls.append(codes))
    slots = runtime._POOL_NAME_QUOTE_SLOTS
    assert slots.acquire(blocking=False) and slots.acquire(blocking=False)
    try:
        resp = client.post(URL, headers=read_token, json=_entries(("etf", "588002")))
    finally:
        slots.release()
        slots.release()
    assert resp.json()["entries"][0] == {"type": "etf", "code": "588002", "name": None, "status": "unavailable"}
    assert calls == []


async def test_a_refused_submit_gives_its_slot_back(monkeypatch):
    user = await ensure_user(*USER)
    loop = asyncio.get_running_loop()

    def refuse(*args, **kwargs):
        raise RuntimeError("executor shut down")

    monkeypatch.setattr(loop, "run_in_executor", refuse)
    for _ in range(3):
        async with async_session() as db:
            rows = await runtime.pool_entry_names(db, [("etf", "588003")], user_id=user.id)
        assert rows == [("etf", "588003", None, "unavailable")]
        assert _free_slots() == 2, "no slot is lost when the call never ran"


async def test_a_bad_code_is_reported_on_its_own_entry(read_token, monkeypatch):
    monkeypatch.setattr(runtime, "fetch_quote", lambda codes, market=None, source=None: _quote_frame({}))
    long_code = "X" * 33
    resp = client.post(URL, headers=read_token, json=_entries(("etf", "511010"), ("us_stock", long_code), ("etf", "   ")))
    assert resp.status_code == 200
    assert resp.json()["entries"] == [
        {"type": "etf", "code": "511010", "name": "国债", "status": "ok"},
        {"type": "us_stock", "code": long_code, "name": None, "status": "invalid"},
        {"type": "etf", "code": "   ", "name": None, "status": "invalid"},
    ]


@pytest.mark.parametrize(
    "body",
    [
        _entries(*[("etf", f"{510000 + i}") for i in range(runtime.POOL_NAMES_MAX_ENTRIES + 1)]),
        _entries(("bond", "019547")),
        {"entries": "510300"},
        {"entries": [{"type": "etf", "code": 510300}]},
    ],
    ids=["too-many", "unknown-type", "not-a-list", "code-not-a-string"],
)
async def test_malformed_requests_are_422(read_token, body):
    assert client.post(URL, headers=read_token, json=body).status_code == 422
