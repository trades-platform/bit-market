"""Tests for the expanded AI insight tool catalog and per-request budgets."""

from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest
from sqlalchemy import delete

from app.services.ai_insight import agent as agent_mod
from app.services.ai_insight.cache import MarketDataCache
from app.services.ai_insight.tools import (
    ToolContext,
    ToolError,
    _analyze_range,
    _compute_indicator,
    _get_constituents,
    _get_quote,
    _list_groups,
    _list_holdings,
    _list_ma_proximity_states,
    _list_trend_states,
    tool_specs,
)
from app.services.indicators import get_engine
from app.services.llm_client import ChatResult, ToolCall

USER = ("aitooluser", "aitoolpass123")
CATALOG = {
    "get_quant_score",
    "get_klines",
    "compute_indicator",
    "get_quote",
    "analyze_range",
    "get_constituents",
    "list_trend_states",
    "list_ma_proximity_states",
    "list_groups",
    "list_holdings",
}


def make_frame(rows: int = 300, start: float = 10.0, step: float = 0.05) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=rows, freq="D")
    close = [start + step * i for i in range(rows)]
    return pd.DataFrame(
        {
            "open": close,
            "high": [c + 0.2 for c in close],
            "low": [c - 0.2 for c in close],
            "close": close,
            "volume": [1000.0 + i for i in range(rows)],
        },
        index=idx,
    )


class FakeCache:
    def __init__(self, frames: dict[str, pd.DataFrame | None]) -> None:
        self._frames = frames

    async def get(self, codes, freq):  # noqa: ARG002
        return {code: self._frames.get(code) for code in codes}


class RaisingCache:
    """Cache that fails if any tool tries to fetch live market data."""

    async def get(self, codes, freq):  # noqa: ARG002
        raise AssertionError("scan tool must not fetch live klines")


@pytest.fixture
async def user_id() -> int:
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Group, Holding, Instrument
    from app.models.ma_proximity_state import MaProximityState
    from app.models.trend_state import TrendState

    await init_db()
    async with async_session() as session:
        await session.execute(delete(Holding))
        await session.execute(delete(Group))
        await session.execute(delete(Instrument))
        await session.execute(delete(TrendState))
        await session.execute(delete(MaProximityState))
        await session.commit()
        user = await get_user_by_username(session, USER[0])
        if user is None:
            user = await create_user(session, USER[0], USER[1])
        return user.id


# --- Registry -------------------------------------------------------------


def test_registry_has_full_catalog():
    specs = tool_specs()
    names = {s.name for s in specs}
    assert names == CATALOG
    assert len(specs) == len(CATALOG)


# --- get_quote ------------------------------------------------------------


def _quote_frame(rows: dict[str, dict]) -> pd.DataFrame:
    return pd.DataFrame.from_dict(rows, orient="index")


async def test_get_quote_owner_scope_and_missing(monkeypatch):
    frame = _quote_frame(
        {"510300": {"price": 4.12, "change_pct": 1.5, "name": "沪深300ETF"}}
    )
    monkeypatch.setattr(
        "app.services.ai_insight.tools.market._fetch_quote", lambda codes: frame
    )
    ctx = ToolContext(owned={"510300": "我的沪深300"}, cache=FakeCache({}))
    out = await _get_quote(ctx, ["510300", "999999"])
    assert out["510300"]["price"] == 4.12
    assert out["510300"]["change_pct"] == 1.5
    # Owner name overrides the backend name.
    assert out["510300"]["name"] == "我的沪深300"
    assert out["999999"]["error"] == "no data available"


async def test_get_quote_explicit_non_owned(monkeypatch):
    frame = _quote_frame({"AAPL": {"price": 190.0, "change_pct": -0.5, "name": "Apple"}})
    monkeypatch.setattr(
        "app.services.ai_insight.tools.market._fetch_quote", lambda codes: frame
    )
    ctx = ToolContext(owned={"510300": "x"}, cache=FakeCache({}))
    out = await _get_quote(ctx, ["AAPL"])
    assert out["AAPL"]["price"] == 190.0
    assert out["AAPL"]["name"] == "Apple"


async def test_get_quote_per_call_cap():
    ctx = ToolContext(owned={}, cache=FakeCache({}))
    with pytest.raises(ToolError):
        await _get_quote(ctx, [str(i) for i in range(51)])


async def test_get_quote_series_fallback_is_per_code(monkeypatch):
    # Older core-data returns a per-symbol Series (not a batch frame). Each code
    # must get its own row, never one shared Series reused across codes.
    per_code = {
        "510300": pd.Series({"price": 4.0, "change_pct": 1.0, "name": "A"}),
        "159915": pd.Series({"price": 2.0, "change_pct": -1.0, "name": "B"}),
    }

    def fake(arg):
        if isinstance(arg, list):
            return None  # force the single-code fallback path
        return per_code.get(arg)

    monkeypatch.setattr("app.services.ai_insight.tools.market._fetch_quote", fake)
    ctx = ToolContext(owned={}, cache=FakeCache({}))
    out = await _get_quote(ctx, ["510300", "159915"])
    assert out["510300"]["price"] == 4.0
    assert out["159915"]["price"] == 2.0


# --- analyze_range --------------------------------------------------------


async def test_analyze_range_stats_and_missing():
    ctx = ToolContext(owned={"510300": "沪深300"}, cache=FakeCache({"510300": make_frame()}))
    out = await _analyze_range(ctx, ["510300", "888"], bars=30)
    assert out["510300"]["freq"] == "1d"
    assert out["510300"]["count"] == 30
    assert "change_percent" in out["510300"]
    assert out["888"]["error"] == "no data available"


# --- get_constituents -----------------------------------------------------


async def test_get_constituents_ok_and_limit(monkeypatch):
    members = pd.DataFrame(
        [{"code": f"00000{i}", "name": f"n{i}", "weight": 1.0 * i} for i in range(5)]
    )
    monkeypatch.setattr(
        "app.services.ai_insight.tools.market._fetch_members",
        lambda code, market=None, source=None: members,
    )
    ctx = ToolContext(owned={}, cache=FakeCache({}))
    out = await _get_constituents(ctx, code="000300", market="cn_index", limit=3)
    assert out["market"] == "cn_index"
    assert len(out["members"]) == 3


async def test_get_constituents_invalid_args():
    ctx = ToolContext(owned={}, cache=FakeCache({}))
    with pytest.raises(ToolError):
        await _get_constituents(ctx, code="", market="cn_index")
    with pytest.raises(ToolError):
        await _get_constituents(ctx, code="000300", market="bogus")


# --- compute_indicator Bollinger %B --------------------------------------


async def test_compute_indicator_bb_matches_engine():
    frame = make_frame()
    ctx = ToolContext(owned={"510300": "x"}, cache=FakeCache({"510300": frame}))
    out = await _compute_indicator(ctx, ["510300"], indicator="bb", period=20, std=2.0)
    assert out["510300"]["indicator"] == "bb"
    assert out["510300"]["std"] == 2.0

    # Mirror the Bollinger screener's engine computation exactly.
    from core_ti.schema import resolve_output_names

    calc = frame.copy()
    engine = get_engine()
    engine.bb(calc, period=20, std=2.0)
    upper_col, _mid, lower_col = resolve_output_names(
        engine.get_indicator("bb").outputs, {"period": 20, "std": 2.0}
    )
    upper = float(calc[upper_col].iloc[-1])
    lower = float(calc[lower_col].iloc[-1])
    close = float(calc["close"].iloc[-1])
    expected = round((close - lower) / (upper - lower), 4)
    assert out["510300"]["value"] == expected


# --- list_trend_states / list_ma_proximity_states -------------------------


async def test_list_trend_states_persisted_no_live_fetch(user_id):
    from app.core.database import async_session
    from app.models.trend_state import TrendState

    async with async_session() as session:
        session.add(
            TrendState(
                type="etf",
                code="510300",
                as_of=datetime(2026, 1, 2, 15, 0, 0),
                s_1d=0.42,
                streak_1d=5,
                ma20_1d=4.1,
                ma60_1d=3.9,
                s_2h=0.1,
                streak_2h=-2,
                ma20_2h=4.0,
                ma60_2h=3.95,
            )
        )
        await session.commit()

        ctx = ToolContext(
            owned={"510300": "沪深300", "999999": "缺失"},
            cache=RaisingCache(),
            session=session,
            user_id=user_id,
        )
        out = await _list_trend_states(ctx)

    assert out["510300"]["timeframes"]["1d"]["streak"] == 5
    assert out["510300"]["timeframes"]["2h"]["streak"] == -2
    assert out["999999"]["error"] == "no scan available"


async def test_list_ma_proximity_states_persisted(user_id):
    from app.core.database import async_session
    from app.models.ma_proximity_state import MaProximityState

    async with async_session() as session:
        for tf in ("1d", "1w"):
            session.add(
                MaProximityState(
                    type="etf",
                    code="510300",
                    timeframe=tf,
                    as_of=datetime(2026, 1, 2, 15, 0, 0),
                    close=4.1,
                    ma20=4.0,
                    ma60=3.9,
                    ma20_angle=12.0,
                    ma60_angle=8.0,
                    dist_ma20=2.5,
                    dist_ma60=5.1,
                    conv_ma20=3,
                    conv_ma60=1,
                )
            )
        await session.commit()

        ctx = ToolContext(
            owned={"510300": "沪深300", "888": "缺失"},
            cache=RaisingCache(),
            session=session,
            user_id=user_id,
        )
        out = await _list_ma_proximity_states(ctx)

    assert set(out["510300"]["timeframes"]) == {"1d", "1w"}
    assert out["510300"]["timeframes"]["1d"]["dist_ma20_pct"] == 2.5
    assert out["888"]["error"] == "no scan available"


async def test_scan_tool_requires_context():
    ctx = ToolContext(owned={"510300": "x"}, cache=FakeCache({}))
    with pytest.raises(ToolError):
        await _list_trend_states(ctx)


# --- scope tools ----------------------------------------------------------


async def test_scope_tools_owner_scoped(user_id):
    from app.core.database import async_session
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Group, Holding, Instrument

    async with async_session() as session:
        other = await get_user_by_username(session, "aitoolother")
        if other is None:
            other = await create_user(session, "aitoolother", "otherpass123")
        session.add(Group(user_id=user_id, type="etf", name="我的组"))
        session.add(Group(user_id=other.id, type="etf", name="别人的组"))
        mine = Instrument(user_id=user_id, type="etf", code="510300", name="沪深300")
        session.add(mine)
        await session.flush()
        session.add(Holding(user_id=user_id, instrument_id=mine.id))
        await session.commit()

        ctx = ToolContext(owned={}, cache=FakeCache({}), session=session, user_id=user_id)
        groups = await _list_groups(ctx)
        holdings = await _list_holdings(ctx)

    assert [g["name"] for g in groups["groups"]] == ["我的组"]
    assert [h["code"] for h in holdings["holdings"]] == ["510300"]


async def test_scope_tools_require_context():
    ctx = ToolContext(owned={}, cache=FakeCache({}))
    with pytest.raises(ToolError):
        await _list_groups(ctx)
    with pytest.raises(ToolError):
        await _list_holdings(ctx)


# --- Per-request budgets --------------------------------------------------


def _agent_cache():
    cache = MarketDataCache.__new__(MarketDataCache)
    cache._cache = {}
    cache._provider = SimpleNamespace(fetch=lambda c, b, f: ({k: make_frame() for k in c}, []))
    return cache


async def _run_budget(monkeypatch, *, tool_call, **budget):
    responses_left = {"n": 8}

    async def fake_chat(provider, turns, tools=None, *, max_tokens=2048):
        # Keep asking for the tool until the loop stops us.
        if responses_left["n"] > 0:
            responses_left["n"] -= 1
            return ChatResult(tool_calls=[tool_call])
        return ChatResult(text="done")

    async def fake_stream(provider, turns, usage_sink=None, *, max_tokens=2048):
        yield "结论"

    monkeypatch.setattr(agent_mod.llm_client, "chat", fake_chat)
    monkeypatch.setattr(agent_mod.llm_client, "stream_chat", fake_stream)

    events = [
        e
        async for e in agent_mod.run_agent(
            provider=SimpleNamespace(system_prompt=""),
            owned={"510300": "沪深300"},
            cache=_agent_cache(),
            messages=[{"role": "user", "content": "分析"}],
            max_tool_rounds=8,
            tool_timeout=5.0,
            max_tokens=2048,
            **budget,
        )
    ]
    return events


async def test_budget_total_tool_call_cap(monkeypatch):
    call = ToolCall(id="t", name="get_klines", arguments={"codes": ["510300"]})
    events = await _run_budget(monkeypatch, tool_call=call, max_total_tool_calls=1)
    reasons = [e["data"].get("reason") for e in events if e["event"] == "status"]
    assert "tool_call_cap" in reasons
    assert events[-1]["event"] == "done"


async def test_budget_total_codes_cap(monkeypatch):
    call = ToolCall(id="t", name="get_klines", arguments={"codes": ["a", "b", "c"]})
    events = await _run_budget(monkeypatch, tool_call=call, max_codes_across_calls=2)
    reasons = [e["data"].get("reason") for e in events if e["event"] == "status"]
    assert "codes_cap" in reasons
    assert events[-1]["event"] == "done"


async def test_budget_wall_clock(monkeypatch):
    call = ToolCall(id="t", name="get_klines", arguments={"codes": ["510300"]})
    events = await _run_budget(monkeypatch, tool_call=call, tool_wall_clock_seconds=0.0)
    reasons = [e["data"].get("reason") for e in events if e["event"] == "status"]
    assert "wall_clock" in reasons
    assert any(e["event"] == "token" for e in events)
    assert events[-1]["event"] == "done"
