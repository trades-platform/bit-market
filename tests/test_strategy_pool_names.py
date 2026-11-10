"""POST /strategies/pool-names: display names for the pool editor (read-only, bounded)."""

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
from app.main import app
from app.models.instrument import Instrument, InstrumentType
from app.services.strategy import runtime
from tests.strategy_helpers import ensure_user, reset_strategy_tables

client = TestClient(app)
USER = ("poolnames", "poolnamespw1234")
URL = "/api/v1/strategies/pool-names"


@pytest.fixture(autouse=True)
async def _db():
    await reset_strategy_tables()
    yield


@pytest.fixture
async def read_token() -> dict:
    from app.crud.pat import create_pat

    user = await ensure_user(*USER)
    async with async_session() as db:
        _, raw = await create_pat(db, user.id, "ro", scope="read")
    return {"Authorization": f"Bearer {raw}"}


def _entries(*pairs: tuple[str, str]) -> dict:
    return {"entries": [{"type": t, "code": c} for t, c in pairs]}


def _quote_frame(names: dict[str, str]) -> pd.DataFrame:
    return pd.DataFrame({"name": names, "price": {c: 1.0 for c in names}}) if names else pd.DataFrame()


def test_needs_credentials():
    assert client.post(URL, json=_entries(("etf", "510300"))).status_code == 401


async def test_names_come_from_catalog_then_preset_label_then_quote(read_token, monkeypatch):
    user = await ensure_user(*USER)
    async with async_session() as db:
        await create_instrument(db, user.id, InstrumentType.ETF, "159901", "深100ETF目录名")
    calls = []

    def fake_quote(codes, market=None, source=None):
        calls.append((list(codes), market, source))
        return _quote_frame({"512170": "医疗ETF"} if market == "cn_etf" else {})

    monkeypatch.setattr(runtime, "fetch_quote", fake_quote)
    resp = client.post(
        URL,
        headers=read_token,  # a read-scoped token is enough: nothing is written
        json=_entries(("etf", "159901"), ("etf", "511010"), ("etf", "512170"), ("cn_stock", "600000"),
                      ("futures", "RB2501"), ("etf", "512170")),
    )
    assert resp.status_code == 200
    assert resp.json()["entries"] == [
        {"type": "etf", "code": "159901", "name": "深100ETF目录名"},
        {"type": "etf", "code": "511010", "name": "国债"},
        {"type": "etf", "code": "512170", "name": "医疗ETF"},
        {"type": "cn_stock", "code": "600000", "name": None},
        {"type": "futures", "code": "RB2501", "name": None},
        {"type": "etf", "code": "512170", "name": "医疗ETF"},
    ], "in request order; unknown names are null"
    assert sorted(calls) == [(["512170"], "cn_etf", None), (["600000"], "cn_stock", None)], (
        "one quote batch per route, only for unnamed codes, each code once; futures are never quoted"
    )


async def test_quote_failure_degrades_to_null_and_writes_nothing(read_token, monkeypatch):
    user = await ensure_user(*USER)
    async with async_session() as db:
        await create_instrument(db, user.id, InstrumentType.ETF, "518881", "")

    def boom(codes, market=None, source=None):
        raise RuntimeError("no backend")

    monkeypatch.setattr(runtime, "fetch_quote", boom)
    resp = client.post(URL, headers=read_token, json=_entries(("etf", "518881")))
    assert resp.status_code == 200
    assert resp.json()["entries"] == [{"type": "etf", "code": "518881", "name": None}]
    async with async_session() as db:
        row = (await db.execute(select(Instrument).where(Instrument.code == "518881"))).scalar_one()
    assert row.name == "", "unlike a run, the editor lookup never backfills the catalog"


async def test_a_slow_quote_is_abandoned_and_its_slot_freed_when_it_ends(monkeypatch):
    # Called directly: TestClient's per-request loop waits for executor threads on teardown,
    # which uvicorn's long-lived loop does not.
    finished = threading.Event()

    def slow(codes, market=None, source=None):
        time.sleep(0.6)
        finished.set()
        return _quote_frame({"588001": "迟到的名字"})

    monkeypatch.setattr(runtime, "fetch_quote", slow)
    monkeypatch.setattr(runtime, "POOL_NAMES_QUOTE_TIMEOUT", 0.1)
    started = time.perf_counter()
    async with async_session() as db:
        rows = await runtime.pool_entry_names(db, [("etf", "588001")])
    assert time.perf_counter() - started < 0.5, "the lookup does not wait for the quote"
    assert rows == [("etf", "588001", None)]
    assert _free_slots() == 1, "the abandoned call still holds its slot while it runs"
    assert await asyncio.to_thread(finished.wait, 2)
    await asyncio.sleep(0.05)
    assert _free_slots() == 2, "and gives it back once the call has ended"


def _free_slots() -> int:
    slots = runtime._POOL_NAME_QUOTE_SLOTS
    taken = [slots.acquire(blocking=False) for _ in range(2)]
    for ok in taken:
        if ok:
            slots.release()
    return sum(taken)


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
    assert resp.json()["entries"][0]["name"] is None and calls == []


@pytest.mark.parametrize(
    "body",
    [
        _entries(*[("etf", f"{510000 + i}") for i in range(runtime.POOL_NAMES_MAX_ENTRIES + 1)]),
        _entries(("bond", "019547")),
        _entries(("etf", "   ")),
        {"entries": "510300"},
    ],
    ids=["too-many", "unknown-type", "blank-code", "not-a-list"],
)
async def test_invalid_requests_are_422(read_token, body):
    assert client.post(URL, headers=read_token, json=body).status_code == 422
