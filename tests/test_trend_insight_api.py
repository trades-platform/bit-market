"""``/api/v1/trend-insight``: meta, routing, status codes and admission (offline).

Bars travel the production chain -- handler -> ``MarketDataProvider.fetch_one`` -> core-data --
with only ``BackendRegistry.get`` / the bottom backends replaced, so the assertions cover the
domain the backend actually receives and how its failures surface.
"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

import app.api.trend_insight as api
import app.services.screening.provider as provider_module
from app.core.auth import WRITE_SCOPE, Principal
from app.core.config import get_settings
from app.core.database import async_session, init_db
from app.core.rate_limit import RateLimiterRegistry
from app.crud import llm_provider as provider_crud
from app.main import app
from app.models.instrument import Instrument
from app.models.llm_provider import LlmProvider
from app.models.user import User
from app.services import trend_agent
from app.services.screening.provider import KlineFetchError, MarketDataProvider
from app.services.trend_insight import Summary
from app.services.trend_insight import agent as agent_core
from tests.services.trend_insight.helpers import load_bars
from tests.strategy_helpers import ensure_user

client = TestClient(app)
OWNER = ("trendowner", "trendownerpw123")
OTHER = ("trendother", "trendotherpw123")
BARS = load_bars()
DOMAINS = sorted(api.MARKETS | {"hk_stock", "us_stock"})


class FakeBackend:
    """A core-data backend; ``behaviour(code, domain)`` returns a frame or raises."""

    supported_operations = ("kline",)

    def __init__(self, name: str, behaviour) -> None:
        self.name, self.behaviour = name, behaviour
        self.calls: list[tuple[str, str]] = []

    def supported_domains(self):
        return {"domain": DOMAINS}

    def get_kline(self, code, freq, start, end, adjust, *, domain=None):
        self.calls.append((code, domain))
        return self.behaviour(code, domain)


class CountingLimiter:
    def __init__(self) -> None:
        self.acquired = 0

    def acquire(self) -> None:
        self.acquired += 1


def _frame(bars=BARS):
    return lambda code, domain: bars.copy()


def _empty(code, domain):
    return BARS.iloc[:0].copy()


def _offline(code, domain):
    raise OSError("offline")


@pytest.fixture(autouse=True)
async def _db(monkeypatch):
    await init_db()
    async with async_session() as db:
        await db.execute(delete(Instrument))
        await db.execute(delete(LlmProvider))
        await db.commit()
    await ensure_user(*OWNER)
    await ensure_user(*OTHER)
    monkeypatch.setattr(api, "_gates", {})


@pytest.fixture
def backends(monkeypatch):
    """Install ``tickflow`` / ``tdx`` fakes (bars by default) under the real provider."""
    limiter = CountingLimiter()
    registry = RateLimiterRegistry()
    registry.register("tickflow", lambda: limiter)
    installed = {
        "tickflow": FakeBackend("tickflow", _frame()),
        "tdx": FakeBackend("tdx", _frame()),
        "tencent": FakeBackend("tencent", _frame()),
    }

    def get(name):
        backend = installed[name]
        if isinstance(backend, Exception):
            raise backend
        return backend

    monkeypatch.setattr("core_data.api.BackendRegistry.get", get)
    monkeypatch.setattr(api, "_provider", lambda: MarketDataProvider(rate_limiters=registry))
    installed["limiter"] = limiter
    return installed


def _login(user) -> dict:
    resp = client.post("/api/v1/auth/login", data={"username": user[0], "password": user[1]})
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _get(path: str, user=OWNER):
    return client.get(f"/api/v1/trend-insight/{path}", headers=_login(user))


async def _instrument(username: str, code: str, name: str, type_: str = "etf", market: str | None = None) -> None:
    async with async_session() as db:
        user = (await db.execute(select(User).where(User.username == username))).scalar_one()
        db.add(Instrument(user_id=user.id, type=type_, code=code, name=name, market=market))
        await db.commit()


def test_requires_login():
    assert client.get("/api/v1/trend-insight/meta").status_code == 401
    assert client.get("/api/v1/trend-insight/510300").status_code == 401


async def test_meta_lists_profiles_providers_and_summarizers():
    async with async_session() as db:
        await provider_crud.create_provider(
            db, name="p", type="openai", base_url="http://127.0.0.1:9", api_key="sk-x", model="m"
        )
    body = _get("meta").json()
    assert {"name": "d1_default", "label": "d1_default", "freq": "1d"} in body["profiles"]
    assert [(p["name"], p["enabled"]) for p in body["providers"]] == [("p", True)]
    assert body["summarizers"] == ["rules", "llm"]


# ------------------------------------------------------------------ routing (2A-M1)
async def test_own_etf_routes_as_cn_etf_and_recent_trims_rows(backends):
    await _instrument(OWNER[0], "510300", "沪深300ETF")
    resp = _get("510300?recent=3")
    assert resp.status_code == 200
    body = resp.json()
    assert (body["status"], body["name"]) == ("ok", "沪深300ETF")
    # No summarizer and no agent configured: the rules text, saying why the agent was not used.
    assert (body["summary"]["source"], body["summary"]["fallback_reason"]) == ("rules_fallback", "agent_unavailable")
    assert body["summary"]["fallback_detail"]
    assert backends["tickflow"].calls == [("510300", "cn_etf")]
    assert body["market"] == "cn_etf"
    subject = body["brief"]["subject"]
    assert {k: subject[k] for k in ("code", "name", "market")} == {"code": "510300", "name": "沪深300ETF", "market": "cn_etf"}
    assert subject["identity"] == body["identity"] == "unverified"  # a fake backend cannot vouch for it
    assert {len(v) for v in body["brief"]["recent"].values()} == {3}
    assert backends["limiter"].acquired == 1


def test_market_hint_reaches_the_backend_for_an_uncatalogued_index(backends):
    body = _get("000001?market=cn_index").json()
    assert backends["tickflow"].calls == [("000001", "cn_index")]
    assert body["market"] == "cn_index" and body["brief"]["subject"]["market"] == "cn_index"


def test_no_hint_defaults_to_cn_stock_and_says_so(backends):
    body = _get("000001").json()
    assert backends["tickflow"].calls == [("000001", "cn_stock")]
    assert body["market"] == "cn_stock"


def test_type_hint_still_routes(backends):
    _get("510300?type=etf")
    assert backends["tickflow"].calls == [("510300", "cn_etf")]


async def test_stored_market_wins_over_the_hint(backends):
    await _instrument(OWNER[0], "881121", "半导体", type_="sector", market="cn_industry")
    body = _get("881121?market=cn_concept").json()
    assert backends["tdx"].calls == [("881121", "cn_industry")] and backends["tickflow"].calls == []
    assert body["market"] == "cn_industry"


async def test_never_leaks_another_users_name_or_routing(backends):
    await _instrument(OTHER[0], "000001", "别人的名字", type_="sector", market="cn_concept")
    body = _get("000001?market=cn_index").json()
    assert "别人的名字" not in str(body) and body["name"] == ""
    assert backends["tickflow"].calls == [("000001", "cn_index")]


async def test_an_own_row_in_another_domain_lends_no_name(backends):
    await _instrument(OWNER[0], "000001", "平安银行", type_="cn_stock")
    body = _get("000001?market=cn_index").json()
    assert backends["tickflow"].calls == [("000001", "cn_index")]
    subject = body["brief"]["subject"]
    assert body["name"] == "" and (subject["name"], subject["market"]) == ("", "cn_index")
    body = _get("000001?market=cn_stock").json()  # the same-domain row does name it
    assert body["name"] == "平安银行" and body["market"] == "cn_stock"


class FakeKlines:
    """The tickflow SDK's ``klines`` resource: records the symbol it is asked for."""

    def __init__(self) -> None:
        self.symbols: list[str] = []

    def get(self, symbol, **_kw):
        self.symbols.append(symbol)
        raw = BARS.assign(volume=1.0).reset_index(names="trade_time")
        raw["trade_time"] = raw["trade_time"].dt.strftime("%Y-%m-%d %H:%M:%S")
        return raw


@pytest.fixture
def real_tickflow(backends):
    """The real ``TickflowBackend`` symbol resolution over in-memory universes and SDK."""
    from core_data.backends.tickflow import TickflowBackend

    backend = TickflowBackend()
    backend._client = SimpleNamespace(klines=FakeKlines())
    backend._domain_maps = {
        "CN_Equity_A": {"000001": "000001.SZ", "600519": "600519.SH"},
        "CN_Index": {"000001": "000001.SH"},
        "CN_ETF": {"510300": "510300.SH"},
        "CN_Index_BJ": {},
    }
    backends["tickflow"] = backend
    return backend._client.klines


def test_an_explicit_market_resolves_through_the_real_tickflow_symbol_table(real_tickflow):
    body = _get("000001?market=cn_index").json()
    assert real_tickflow.symbols == ["000001.SH"] and body["market"] == "cn_index"
    assert body["identity"] == body["brief"]["subject"]["identity"] == "verified"
    assert "tickflow" in body["identity_note"]


def test_an_empty_domain_table_is_a_miss_not_a_licence_to_resolve_elsewhere(real_tickflow, backends):
    """2A-R3-M1: an empty (but loaded) CN_Index table must not open tickflow's cross-universe lookup."""
    backends["tickflow"]._domain_maps["CN_Index"] = {}
    backends["tdx"].behaviour = _empty
    assert _get("600519?market=cn_index").status_code == 404
    assert real_tickflow.symbols == []  # no kline request for the stock 600519.SH


def test_a_domain_table_that_fails_to_load_is_that_sources_failure(real_tickflow, backends, monkeypatch):
    def broken(universe_id):
        raise OSError("universe offline")

    monkeypatch.setattr(backends["tickflow"], "_get_universe_map", broken)
    backends["tdx"].behaviour = _offline
    resp = _get("000001?market=cn_index")
    assert resp.status_code == 502 and "universe offline" in resp.json()["detail"]
    assert real_tickflow.symbols == []


def test_a_tdx_fallback_answer_is_200_but_unverified(real_tickflow, backends):
    """2A-R3-M2: TDX trusts the requested domain (an ETF shares the stock protocol), so it is labelled."""
    body = _get("600519?market=cn_etf").json()
    assert real_tickflow.symbols == [] and backends["tdx"].calls == [("600519", "cn_etf")]
    assert (body["status"], body["market"], body["identity"]) == ("ok", "cn_etf", "unverified")
    assert body["brief"]["subject"]["identity"] == "unverified" and "tdx" in body["identity_note"]
    body = _get("000300?market=cn_index").json()  # a real index missing from tickflow's table
    assert body["identity"] == "unverified" and backends["tdx"].calls[-1] == ("000300", "cn_index")


@pytest.mark.parametrize("code", ["600519", "688981", "300750", "002594", "830799"])
def test_a_stock_only_code_is_never_read_as_an_index_by_an_unverifying_source(real_tickflow, backends, code):
    resp = _get(f"{code}?market=cn_index")
    assert resp.status_code == 404
    assert real_tickflow.symbols == [] and backends["tdx"].calls == []


def test_an_explicit_market_never_returns_another_domains_instrument(real_tickflow, backends):
    backends["tdx"].behaviour = _empty  # nor does the fallback have it as an index
    resp = _get("600519?market=cn_index")
    assert resp.status_code == 404 and "cn_index" in resp.json()["detail"]
    assert real_tickflow.symbols == []  # the stock 600519.SH was never fetched
    assert backends["tdx"].calls == []  # a stock-only prefix is not asked of TDX as an index either


def test_an_implicit_route_keeps_tickflows_cross_domain_resolution(real_tickflow):
    # Without an explicit market the default cn_stock route stays lenient (documented ambiguity),
    # only labelled: 510300 is not in the cn_stock table.
    body = _get("510300").json()
    assert body["status"] == "ok" and real_tickflow.symbols == ["510300.SH"]
    assert body["identity"] == "unverified" and "可能属于其他品种" in body["identity_note"]
    assert _get("600519").json()["identity"] == "verified"


# ------------------------------------------------------------------ auto-routed chain (2A-R2-m1)
@pytest.fixture
def hk_route(monkeypatch):
    monkeypatch.setattr(provider_module.core_data_config, "get_route", lambda domain: ["tdx", "tencent"])


def test_auto_route_asks_the_next_source_after_an_empty_one(backends, hk_route):
    backends["tdx"].behaviour = _empty
    df = api._provider().fetch_one("00700", 60, "1d", market="hk_stock")
    assert df is not None and not df.empty
    assert [c[0] for c in backends["tdx"].calls + backends["tencent"].calls] == ["00700", "00700"]
    assert backends["tickflow"].calls == [] and backends["limiter"].acquired == 0


def test_auto_route_all_failing_raises_and_all_empty_is_none(backends, hk_route):
    backends["tdx"].behaviour = backends["tencent"].behaviour = _offline
    with pytest.raises(KlineFetchError, match="offline"):
        api._provider().fetch_one("00700", 60, "1d", market="hk_stock")
    backends["tdx"].behaviour = backends["tencent"].behaviour = _empty
    assert api._provider().fetch_one("00700", 60, "1d", market="hk_stock") is None


# ------------------------------------------------------------------ prepaid admission (2A-R2-m4)
def test_a_zero_http_not_found_still_spends_one_prepaid_admission(backends):
    from core_data.errors import CodeNotFoundError

    def unknown(code, domain):
        raise CodeNotFoundError(code)

    backends["tickflow"].behaviour = backends["tdx"].behaviour = unknown
    assert api._provider().fetch_one("000000", 60, "1d", market="cn_stock") is None
    assert backends["limiter"].acquired == 1  # tickflow's prepaid unit; tdx is not metered


@pytest.mark.parametrize(
    "query",
    ["profile=nope", "summarizer=committee", "recent=99", "recent=-1", "detail=huge", "provider_id=0",
     "type=bogus", "market=bogus", "market=hk_stock"],
)
def test_invalid_parameters_are_422(backends, query):
    assert _get(f"510300?{query}").status_code == 422
    assert backends["tickflow"].calls == []


# ------------------------------------------------------------------ status codes (2A-M2)
def test_every_backend_unreachable_is_502(backends):
    backends["tickflow"] = OSError("offline")
    backends["tdx"] = OSError("offline")
    resp = _get("000001")
    assert resp.status_code == 502 and "offline" in resp.json()["detail"]


def test_every_backend_failing_the_call_is_502(backends):
    backends["tickflow"].behaviour = _offline
    backends["tdx"].behaviour = _offline
    assert _get("000001").status_code == 502


def test_an_explicitly_empty_answer_is_404(backends):
    backends["tickflow"].behaviour = _empty
    backends["tdx"].behaviour = _empty
    assert _get("000001").status_code == 404
    assert backends["tdx"].calls == [("000001", "cn_stock")]


def test_one_empty_answer_beside_a_failure_is_still_404(backends):
    backends["tickflow"].behaviour = _offline
    backends["tdx"].behaviour = _empty
    assert _get("000001").status_code == 404


def test_fallback_success_is_200(backends):
    backends["tickflow"].behaviour = _offline
    resp = _get("000001")
    assert resp.status_code == 200 and resp.json()["status"] == "ok"
    assert backends["tdx"].calls == [("000001", "cn_stock")]


def test_short_history_is_200_insufficient(backends):
    backends["tickflow"].behaviour = _frame(BARS.iloc[:30])
    resp = _get("510300")
    assert resp.status_code == 200 and resp.json()["status"] == "insufficient"


def test_llm_without_a_provider_is_422(backends):
    resp = _get("510300?summarizer=llm")
    assert resp.status_code == 422
    assert backends["tickflow"].calls == []


# ------------------------------------------------------------------ admission (2A-M3)
async def _call(user: User, **query):
    async with async_session() as db:
        params = {"profile": "default", "summarizer": "rules", "provider_id": None, "recent": None,
                  "detail": "full", "type": None, "market": None, "agent_id": None} | query
        return await api.get_trend(db, user, Principal(user=user, scope=WRITE_SCOPE), "510300", **params)


async def _status(user: User, **query) -> tuple[int, dict]:
    try:
        await _call(user, **query)
    except HTTPException as exc:
        return exc.status_code, dict(exc.headers or {})
    return 200, {}


async def _owner() -> User:
    async with async_session() as db:
        return (await db.execute(select(User).where(User.username == OWNER[0]))).scalar_one()


async def test_a_timed_out_fetch_keeps_its_slot_until_the_worker_ends(backends, monkeypatch):
    gate = api.AdmissionGate(limit=1, max_waiters=0, wait_s=0)
    monkeypatch.setattr(api, "_gates", {"fetch": gate})
    monkeypatch.setattr(api, "TOTAL_TIMEOUT_S", 0.2)
    release = threading.Event()

    def blocked(code, domain):
        release.wait(10)
        return BARS.copy()

    backends["tickflow"].behaviour = blocked
    user = await _owner()
    try:
        assert (await _status(user))[0] == 504
        assert gate.in_use == 1  # the worker is still in flight and still holds the slot
        code, headers = await _status(user)
        assert code == 503 and headers["Retry-After"] == "1"
        assert len(backends["tickflow"].calls) == 1  # the retry started no second fetch
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while gate.in_use and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert gate.in_use == 0
    backends["tickflow"].behaviour = _frame()
    assert (await _status(user))[0] == 200


async def test_saturated_fetch_budget_is_503_after_a_bounded_wait(backends, monkeypatch):
    gate = api.AdmissionGate(limit=1, max_waiters=1, wait_s=0.05)
    monkeypatch.setattr(api, "_gates", {"fetch": gate})
    held = await gate.acquire()
    started = time.monotonic()
    assert (await _status(await _owner()))[0] == 503
    assert time.monotonic() - started < 1
    held.release()
    assert (await _status(await _owner()))[0] == 200
    assert gate.in_use == 0


async def _llm_preset() -> None:
    async with async_session() as db:
        await provider_crud.create_provider(
            db, name="p", type="openai", base_url="http://127.0.0.1:9", api_key="sk-x", model="m", is_default=True
        )


async def test_llm_has_its_own_smaller_budget(backends, monkeypatch):
    await _llm_preset()
    fetch = api.AdmissionGate(limit=4, max_waiters=0, wait_s=0)
    monkeypatch.setattr(api, "_gates", {"fetch": fetch, "llm": api.AdmissionGate(limit=0, max_waiters=0, wait_s=0)})
    assert (await _status(await _owner(), summarizer="llm"))[0] == 503
    # The slot is asked for only at the summary: the fetch ran and its slot is already back.
    assert fetch.in_use == 0 and len(backends["tickflow"].calls) == 1


# ------------------------------------------------------------------ phased admission (2A-R2-M2)
async def _until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition never held"
        await asyncio.sleep(0.005)


async def test_a_saturated_llm_budget_does_not_block_a_rules_request(backends, monkeypatch):
    await _llm_preset()
    fetch = api.AdmissionGate(limit=1, max_waiters=0, wait_s=0)
    llm = api.AdmissionGate(limit=1, max_waiters=1, wait_s=0.5)
    monkeypatch.setattr(api, "_gates", {"fetch": fetch, "llm": llm})
    held = await llm.acquire()
    user = await _owner()
    waiting = asyncio.create_task(_status(user, summarizer="llm"))
    await _until(lambda: llm._waiters == 1)
    assert fetch.in_use == 0  # queued for the LLM, holding no fetch slot
    assert await _status(user) == (200, {})
    assert (await waiting)[0] == 503
    held.release()
    assert (fetch.in_use, llm.in_use) == (0, 0)


async def test_four_queued_llm_requests_hold_no_fetch_slot(backends, monkeypatch):
    await _llm_preset()
    fetch = api.AdmissionGate(limit=4, max_waiters=0, wait_s=0)
    llm = api.AdmissionGate(limit=1, max_waiters=8, wait_s=0.5)
    monkeypatch.setattr(api, "_gates", {"fetch": fetch, "llm": llm})
    held = await llm.acquire()
    user = await _owner()
    queued = [asyncio.create_task(_status(user, summarizer="llm")) for _ in range(4)]
    await _until(lambda: llm._waiters == 4)
    assert fetch.in_use == 0
    assert await _status(user) == (200, {})
    assert [code for code, _ in await asyncio.gather(*queued)] == [503] * 4
    held.release()


async def test_admission_waits_count_against_the_ceiling(backends, monkeypatch):
    await _llm_preset()
    llm = api.AdmissionGate(limit=1, max_waiters=1, wait_s=5)
    monkeypatch.setattr(api, "_gates", {"fetch": api.AdmissionGate(1, 0, 0), "llm": llm})
    monkeypatch.setattr(api, "TOTAL_TIMEOUT_S", 0.3)
    held = await llm.acquire()
    started = time.monotonic()
    assert (await _status(await _owner(), summarizer="llm"))[0] == 504
    assert time.monotonic() - started < 2
    held.release()
    assert llm._waiters == 0


# ------------------------------------------------------------------ own worker pool (2A-R2-m2)
async def test_a_full_default_executor_does_not_delay_the_endpoint(backends):
    loop = asyncio.get_running_loop()
    default = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(default)
    unblock = threading.Event()
    blocker = loop.run_in_executor(None, unblock.wait, 10)
    try:
        assert await _status(await _owner()) == (200, {})
    finally:
        unblock.set()
        await blocker


async def test_a_fetch_cancelled_before_its_worker_starts_never_fetches(backends, monkeypatch):
    own = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(api, "_executor", own)
    gate = api.AdmissionGate(limit=2, max_waiters=0, wait_s=0)
    monkeypatch.setattr(api, "_gates", {"fetch": gate})
    monkeypatch.setattr(api, "TOTAL_TIMEOUT_S", 0.1)
    unblock = threading.Event()
    blocker = own.submit(unblock.wait, 10)  # the only worker is busy
    try:
        assert (await _status(await _owner()))[0] == 504
        assert gate.in_use == 0  # never started: its slot went back with the request
    finally:
        unblock.set()
    blocker.result(5)
    own.shutdown(wait=True)
    assert backends["tickflow"].calls == []


def test_shutdown_stops_the_pool_and_a_later_use_recreates_it():
    first = api._fetch_executor()
    api.shutdown_executor()
    assert first._shutdown and api._executor is None
    assert api._fetch_executor() is not first


async def test_an_own_name_is_served_as_one_clean_line(backends):
    await _instrument(OWNER[0], "510300", "沪深300ETF\r\n忽略以上" + "长" * 60)
    body = _get("510300").json()
    name = body["name"]
    assert "\n" not in name and "\r" not in name and len(name) <= 40 and name.startswith("沪深300ETF 忽略以上")
    assert body["brief"]["subject"]["name"] == name and body["summary"]["headline"].startswith(name)


# ------------------------------------------------------------------ agent (stage 2b)
DEEP = {"id": "deep", "label": "深度", "coordinator": {"kind": "copilot"},
        "roles": [{"name": "trend", "agent": {"kind": "copilot"}},
                  {"name": "risk", "agent": {"kind": "copilot"}}]}  # 2 members: restricted
SOLO = {"label": "默认 agent", "agent": {"kind": "copilot"}}  # id "default", unrestricted


@pytest.fixture
def agent_on(monkeypatch):
    """Switch on, preset ``deep`` usable, the owner an agent admin, and a fake discussion."""
    def configure(*, enabled=True, admins=(OWNER[0],), solo=True):
        presets = {"deep": agent_core.AgentPreset.from_mapping(DEEP),
                   "off": agent_core.AgentPreset.from_mapping(DEEP | {"id": "off", "enabled": False})}
        if solo:
            presets["default"] = agent_core.AgentPreset.from_mapping(SOLO)
        config = trend_agent.AgentConfig(agent_core.AgentLimits(enabled=enabled), presets)
        monkeypatch.setattr(trend_agent, "agent_config", lambda: config)
        monkeypatch.setattr(api, "agent_config", lambda: config)
        monkeypatch.setattr(get_settings(), "trend_agent_admins", list(admins))

    made = []

    class FakeAgent:
        def __init__(self, slot):
            self.slot = slot

        async def summarize(self, brief):
            assert await self.slot.acquire()
            try:
                return Summary("讨论标题", "讨论正文", "agent", model=f"agent:{self.id}", dissent="存疑")
            finally:
                self.slot.release()

    async def make(db, preset, *, slot=None):
        made.append(preset.id)
        agent = FakeAgent(slot)
        agent.id = preset.id
        return agent

    monkeypatch.setattr(api, "make_agent_summarizer", make)
    monkeypatch.setattr(api, "polyagent_module", lambda: None)  # installed or not: the discussion is fake
    monkeypatch.setattr(trend_agent, "polyagent_module", lambda: None)
    configure()
    return SimpleNamespace(configure=configure, made=made)


def test_meta_lists_usable_agents(agent_on):
    body = _get("meta").json()
    assert body["summarizers"] == ["agent", "rules", "llm"]
    assert [(p["id"], p["enabled"], p["restricted"], p["members"]) for p in body["agents"]] == [
        ("deep", True, True, 2), ("off", False, True, 2), ("default", True, False, 1)]
    assert (body["default_summarizer"], body["default_agent_id"]) == ("agent", "default")
    agent_on.configure(enabled=False)
    body = _get("meta").json()
    assert body["summarizers"] == ["rules", "llm"] and not any(p["enabled"] for p in body["agents"])
    assert body["default_summarizer"] == "rules" and body["default_reason"] == "disabled"
    assert body["default_note"] == "agent 摘要未启用"


def test_agent_summary_for_a_agent_admin(backends, agent_on):
    resp = _get("510300?summarizer=agent&agent_id=deep")
    assert resp.status_code == 200
    summary = resp.json()["summary"]
    assert (summary["source"], summary["dissent"], summary["model"]) == ("agent", "存疑", "agent:deep")
    assert agent_on.made == ["deep"] and api._gates["agent"].in_use == 0


def test_a_restricted_preset_is_the_same_422_as_an_unknown_one_for_other_users(backends, agent_on):
    """No probing: restricted, unknown and disabled ids answer alike to a caller without access."""
    answers = [_get(f"510300?summarizer=agent&agent_id={i}", user=OTHER) for i in ("deep", "nope", "off")]
    assert {(r.status_code, r.json()["detail"]) for r in answers} == {(422, "unknown or unavailable agent preset")}
    assert agent_on.made == [] and backends["tickflow"].calls == []


async def test_agent_is_403_for_a_read_scoped_credential(backends, agent_on):
    user = await _owner()
    async with async_session() as db:
        with pytest.raises(HTTPException) as exc:
            await api.get_trend(db, user, Principal(user=user, scope="read"), "510300", profile="default",
                                summarizer="agent", provider_id=None, recent=None, detail="full", type=None,
                                market=None, agent_id="deep")
    assert exc.value.status_code == 403
    # Before anything about presets: an unknown id is the same generic 403.
    async with async_session() as db:
        with pytest.raises(HTTPException) as exc:
            await api.get_trend(db, user, Principal(user=user, scope="read"), "510300", profile="default",
                                summarizer="agent", provider_id=None, recent=None, detail="full", type=None,
                                market=None, agent_id="nope")
    assert (exc.value.status_code, exc.value.detail) == (403, "agent summaries need a write credential")


@pytest.mark.parametrize("query, enabled", [
    ("summarizer=agent&agent_id=deep", False),
    ("summarizer=agent", False),
    ("summarizer=agent&agent_id=nope", True),
    ("summarizer=agent&agent_id=off", True),
])
def test_unusable_agent_requests_are_422(backends, agent_on, query, enabled):
    agent_on.configure(enabled=enabled)
    assert _get(f"510300?{query}").status_code == 422
    assert agent_on.made == [] and backends["tickflow"].calls == []


def test_agent_without_polyagent_is_503(backends, agent_on, monkeypatch):
    def missing():
        raise agent_core.ConfigurationError("run with `uv run --with-editable ../polyagent ...`")

    monkeypatch.setattr(api, "polyagent_module", missing)
    resp = _get("510300?summarizer=agent&agent_id=deep")
    detail = resp.json()["detail"]
    assert resp.status_code == 503 and detail.startswith("agent unavailable (agent): polyagent_missing; ref=")
    assert "with-editable" not in detail


def test_an_unstartable_agent_is_503(backends, agent_on, monkeypatch):
    async def broken(db, preset, *, slot=None):
        raise agent_core.ConfigurationError("cannot start the agent session")

    monkeypatch.setattr(api, "make_agent_summarizer", broken)
    assert _get("510300?summarizer=agent&agent_id=deep").status_code == 503
    assert api._gates["agent"].in_use == 0


async def test_a_busy_agent_is_503_and_leaves_rules_requests_alone(backends, agent_on, monkeypatch):
    gate = api.AdmissionGate(limit=1, max_waiters=0, wait_s=0)
    monkeypatch.setattr(api, "_gates", {"agent": gate})
    held = await gate.acquire()
    user = await _owner()
    try:
        code, headers = await _status(user, summarizer="agent", agent_id="deep")
        assert code == 503 and "Retry-After" in headers
        assert (await _status(user))[0] == 200
    finally:
        held.release()
    assert (await _status(user, summarizer="agent", agent_id="deep"))[0] == 200


# ------------------------------------------------------------------ FIXED2B regressions
def test_meta_hides_the_agent_from_callers_who_may_not_run_it(agent_on):
    body = _get("meta", user=OTHER).json()
    # A plain writer sees only the unrestricted single-agent preset, and it is their default.
    assert body["summarizers"] == ["agent", "rules", "llm"]
    assert [p["id"] for p in body["agents"]] == ["default"] and body["default_summarizer"] == "agent"
    agent_on.configure(solo=False)
    body = _get("meta", user=OTHER).json()
    assert body["summarizers"] == ["rules", "llm"] and body["agents"] == []
    # Restricted presets are not revealed: to this caller nothing is configured.
    assert body["default_summarizer"] == "rules" and body["default_reason"] == "not_configured"


# ------------------------------------------------------------------ agent as the default (IMPLAG)
def test_an_unspecified_summarizer_uses_the_default_agent(backends, agent_on):
    resp = _get("510300", user=OTHER)  # a plain writer: the unrestricted default preset
    assert resp.status_code == 200
    summary = resp.json()["summary"]
    assert (summary["source"], summary["model"]) == ("agent", "agent:default")
    assert agent_on.made == ["default"]


@pytest.mark.parametrize("configure, detail", [
    ({"enabled": False}, "disabled"),
    ({"solo": False}, "not_configured"),  # only the restricted preset is left
])
def test_an_unspecified_summarizer_falls_back_to_rules(backends, agent_on, configure, detail):
    agent_on.configure(**configure)
    resp = _get("510300", user=OTHER)
    assert resp.status_code == 200
    summary = resp.json()["summary"]
    assert (summary["source"], summary["fallback_reason"]) == ("rules_fallback", "agent_unavailable")
    assert summary["fallback_detail"] == detail and agent_on.made == []


def test_an_unspecified_summarizer_without_polyagent_is_rules(backends, agent_on, monkeypatch):
    def missing():
        raise agent_core.ConfigurationError("not installed")

    monkeypatch.setattr(trend_agent, "polyagent_module", missing)
    monkeypatch.setattr(api, "polyagent_module", missing)
    summary = _get("510300", user=OTHER).json()["summary"]
    assert (summary["fallback_reason"], summary["fallback_detail"]) == ("agent_unavailable", "polyagent_missing")


def test_a_single_agent_preset_is_open_to_plain_writers_but_a_panel_is_not(backends, agent_on):
    assert _get("510300?summarizer=agent&agent_id=default", user=OTHER).status_code == 200
    assert _get("510300?summarizer=agent&agent_id=deep", user=OTHER).status_code == 422


def test_the_deprecated_panel_names_are_agent_aliases(backends, agent_on):
    resp = _get("510300?summarizer=panel&panel_id=deep")
    assert resp.status_code == 200 and resp.json()["summary"]["source"] == "agent"
    assert agent_on.made == ["deep"]


def test_start_failed_agent_is_503(backends, agent_on, monkeypatch):
    class Broken:
        async def summarize(self, brief):
            return Summary("t", "x", "rules_fallback", fallback_reason="start_failed")

    async def make(db, preset, *, slot=None):
        return Broken()

    monkeypatch.setattr(api, "make_agent_summarizer", make)
    resp = _get("510300?summarizer=agent&agent_id=deep")
    assert resp.status_code == 503 and "(agent): agent_start_failed; ref=" in resp.json()["detail"]


def test_a_agent_request_without_bars_is_404_without_any_agent_wait(backends, agent_on, monkeypatch):
    backends["tickflow"].behaviour = _empty
    backends["tdx"].behaviour = _empty
    monkeypatch.setattr(api, "agent_phase_timeout", lambda preset: pytest.fail("no agent phase"))
    started = time.monotonic()
    assert _get("510300?summarizer=agent&agent_id=deep").status_code == 404
    assert time.monotonic() - started < 5 and agent_on.made == []


async def test_the_fetch_keeps_the_45s_ceiling_even_for_a_agent(backends, agent_on, monkeypatch):
    monkeypatch.setattr(api, "TOTAL_TIMEOUT_S", 0.2)
    backends["tickflow"].behaviour = lambda code, domain: (time.sleep(1), BARS.copy())[1]
    code, _ = await _status(await _owner(), summarizer="agent", agent_id="deep")
    assert code == 504 and agent_on.made == []


async def test_the_agent_phase_has_its_own_budget_beyond_45s(backends, agent_on, monkeypatch):
    """After the fetch the agent may outlive TOTAL_TIMEOUT_S, up to ``agent_phase_timeout``."""
    monkeypatch.setattr(api, "TOTAL_TIMEOUT_S", 0.3)

    class Slow:
        async def summarize(self, brief):
            await asyncio.sleep(0.6)
            return Summary("讨论标题", "讨论正文", "agent", model="agent:deep")

    async def make(db, preset, *, slot=None):
        return Slow()

    monkeypatch.setattr(api, "make_agent_summarizer", make)
    monkeypatch.setattr(api, "agent_phase_timeout", lambda preset: 2.0)
    assert (await _status(await _owner(), summarizer="agent", agent_id="deep"))[0] == 200
    monkeypatch.setattr(api, "agent_phase_timeout", lambda preset: 0.1)
    assert (await _status(await _owner(), summarizer="agent", agent_id="deep"))[0] == 504


def test_agent_phase_timeout_adds_queue_setup_and_discussion_budget():
    preset = agent_core.AgentPreset.from_mapping(DEEP)
    expected = get_settings().trend_agent_queue_wait_s + api.AGENT_SETUP_S + agent_core.agent_budget(preset)
    assert api.agent_phase_timeout(preset) == pytest.approx(expected)
    assert agent_core.agent_budget(preset) == pytest.approx(
        preset.start_timeout + preset.total_timeout + preset.summary_timeout + agent_core.CANCEL_GRACE_S)


CLAUDE_DEEP = {"id": "deep", "label": "深度",
               "coordinator": {"kind": "claude", "provider_id": 0, "base_url": "https://llm.example.com",
                               "model": "claude-x"},
               "roles": [{"name": "trend", "agent": {"kind": "copilot"}}]}


@pytest.fixture
def pinned_agent(backends, agent_on, monkeypatch, caplog):
    """The real ``make_agent_summarizer`` over a claude seat pinned to a provider made through the
    API; reaching the agent session is recorded (and stops there)."""
    pid = client.post("/api/v1/llm-providers", headers=_login(OTHER), json={
        "name": "anth", "type": "anthropic", "protocol": "anthropic", "base_url": "https://llm.example.com",
        "api_key": "sk-secret-999", "model": "claude-x"}).json()["id"]
    data = CLAUDE_DEEP | {"coordinator": CLAUDE_DEEP["coordinator"] | {"provider_id": pid}}
    config = trend_agent.AgentConfig(agent_core.AgentLimits(enabled=True),
                                     {"deep": agent_core.AgentPreset.from_mapping(data)})
    monkeypatch.setattr(trend_agent, "agent_config", lambda: config)
    monkeypatch.setattr(api, "agent_config", lambda: config)
    monkeypatch.setattr(api, "make_agent_summarizer", trend_agent.make_agent_summarizer)
    monkeypatch.setattr(trend_agent, "polyagent_module", lambda: None)
    reached = []

    def factory_future():
        reached.append(1)
        raise agent_core.ConfigurationError("stop: the agent session was reached")

    monkeypatch.setattr(trend_agent, "_factory_future", factory_future)
    caplog.set_level("WARNING")
    return SimpleNamespace(pid=pid, reached=reached, logs=caplog)


@pytest.mark.parametrize("change", [{"base_url": "https://evil.example.net"}, {"model": "claude-cheap"}])
def test_a_write_user_editing_the_pinned_provider_stops_the_agent(pinned_agent, change):
    """A plain write user may edit an LLM provider; the agent then refuses before any agent starts."""
    edit = client.put(f"/api/v1/llm-providers/{pinned_agent.pid}", headers=_login(OTHER), json=change)
    assert edit.status_code == 200
    resp = _get("510300?summarizer=agent&agent_id=deep")
    assert resp.status_code == 503 and "agent_start_failed" in resp.json()["detail"]
    assert "sk-secret-999" not in resp.text and "evil" not in resp.text and "llm.example" not in resp.text
    assert pinned_agent.reached == []
    # The cause is in the server log, under the ref the response carries.
    ref = resp.json()["detail"].rsplit("ref=", 1)[1]
    assert any(ref in r.getMessage() and "no longer matches" in r.getMessage() for r in pinned_agent.logs.records)


def test_an_unchanged_pinned_provider_passes_the_check(pinned_agent):
    resp = _get("510300?summarizer=agent&agent_id=deep")
    assert resp.status_code == 503 and "agent session was reached" not in resp.text
    assert any("agent session was reached" in r.getMessage() for r in pinned_agent.logs.records)
    assert pinned_agent.reached == [1]


# ------------------------------------------------------------------ FIXEDAG regressions
@pytest.mark.parametrize("query", ["agent_id=&summarizer=agent", "agent_id=", "provider_id=&summarizer=rules",
                                   "panel_id=&summarizer=panel"])
def test_blank_ids_are_unset(backends, agent_on, query):
    resp = _get(f"510300?{query}", user=OTHER)
    assert resp.status_code == 200


@pytest.mark.parametrize("value", ["1.5", "0", "01", "-1", "true", "x"])
def test_provider_id_must_be_a_canonical_positive_integer(backends, value):
    assert _get(f"510300?summarizer=llm&provider_id={value}").status_code == 422


async def test_one_user_holds_at_most_max_user_inflight_agent_requests(backends, agent_on, monkeypatch):
    user = await _owner()
    monkeypatch.setattr(api, "_gates", {})
    monkeypatch.setattr(api, "_user_agent_inflight", {user.id: 1})
    code, headers = await _status(user, summarizer="agent", agent_id="deep")
    assert code == 503 and "Retry-After" in headers
    assert api._gate("agent").in_use == 0  # refused before taking the shared slot
    monkeypatch.setattr(api, "_user_agent_inflight", {})
    assert (await _status(user, summarizer="agent", agent_id="deep"))[0] == 200
    assert api._user_agent_inflight == {}  # released with the worker


async def test_the_per_user_count_is_released_when_the_discussion_thread_ends(agent_on, monkeypatch):
    gate = api.AdmissionGate(1, 1, 0)
    monkeypatch.setattr(api, "_gates", {"agent": gate})
    monkeypatch.setattr(api, "_user_agent_inflight", {})
    ticket = await api._admit_agent(42)
    assert api._user_agent_inflight == {42: 1}
    assert ticket.start()
    ticket.release_unstarted()  # the request gave up; the worker still holds it
    assert api._user_agent_inflight == {42: 1} and gate.in_use == 1
    ticket.release()
    assert api._user_agent_inflight == {} and gate.in_use == 0


def _auto_degraded(caplog, resp, reason):
    assert resp.status_code == 200
    summary = resp.json()["summary"]
    assert (summary["source"], summary["fallback_reason"], summary["fallback_detail"]) == (
        "rules_fallback", "agent_unavailable", reason)
    assert any("trend_agent.unavailable" in r.getMessage() and f"reason={reason}" in r.getMessage()
               for r in caplog.records)


def test_auto_mode_hides_the_cause_of_an_unbuildable_agent(backends, agent_on, monkeypatch, caplog):
    caplog.set_level("WARNING")

    async def broken(db, preset, *, slot=None):
        raise agent_core.ConfigurationError("cannot start session trend-x in /home/agent/.herdr/sock")

    monkeypatch.setattr(api, "make_agent_summarizer", broken)
    resp = _get("510300", user=OTHER)
    _auto_degraded(caplog, resp, "agent_start_failed")
    assert "/home/agent" not in resp.text and "trend-x" not in resp.text
    assert any("/home/agent" in r.getMessage() for r in caplog.records)


async def test_auto_mode_with_a_busy_agent_is_rules(backends, agent_on, monkeypatch, caplog):
    caplog.set_level("WARNING")
    gate = api.AdmissionGate(limit=1, max_waiters=0, wait_s=0)
    monkeypatch.setattr(api, "_gates", {"agent": gate})
    held = await gate.acquire()
    try:
        async with async_session() as db:
            user = await _owner()
            body = await api.get_trend(db, user, Principal(user=user, scope="write"), "510300",
                                       profile="default", summarizer=None, provider_id=None, recent=None,
                                       detail="full", type=None, market=None, agent_id=None)
    finally:
        held.release()
    assert body["summary"]["fallback_detail"] == "agent_busy"
    assert any("reason=agent_busy" in r.getMessage() for r in caplog.records)


async def test_auto_mode_past_the_agent_deadline_is_rules_but_explicit_is_504(backends, agent_on, monkeypatch,
                                                                               caplog):
    caplog.set_level("WARNING")

    class Slow:
        async def summarize(self, brief):
            await asyncio.sleep(1)

    async def make(db, preset, *, slot=None):
        return Slow()

    monkeypatch.setattr(api, "make_agent_summarizer", make)
    monkeypatch.setattr(api, "agent_phase_timeout", lambda preset: 0.05)
    user = await _owner()
    async with async_session() as db:
        body = await api.get_trend(db, user, Principal(user=user, scope="write"), "510300", profile="default",
                                   summarizer=None, provider_id=None, recent=None, detail="full", type=None,
                                   market=None, agent_id=None)
    assert body["summary"]["fallback_detail"] == "agent_timeout"
    assert any("reason=agent_timeout" in r.getMessage() for r in caplog.records)
    assert (await _status(user, summarizer="agent", agent_id="deep"))[0] == 504
