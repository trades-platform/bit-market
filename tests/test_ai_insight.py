import json

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app
from app.services import llm_client
from app.services.ai_insight import agent as agent_mod
from app.services.ai_insight.cache import MarketDataCache
from app.services.ai_insight.tools import (
    ToolContext,
    ToolError,
    _compute_indicator,
    _get_klines,
    _get_quant_score,
    tool_specs,
)
from app.services.llm_client import (
    ANTHROPIC,
    OPENAI,
    ChatResult,
    ToolCall,
    _to_anthropic,
    _to_openai_messages,
    render_tools,
)

client = TestClient(app)

USER = ("aiinsightuser", "aiinsightpass123")


@pytest.fixture(autouse=True)
async def _seed_and_clean():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Group, Holding, Instrument, InstrumentGroupLink

    await init_db()
    async with async_session() as session:
        await session.execute(delete(InstrumentGroupLink))
        await session.execute(delete(Holding))
        await session.execute(delete(Group))
        await session.execute(delete(Instrument))
        await session.commit()
        if not await get_user_by_username(session, USER[0]):
            await create_user(session, USER[0], USER[1])


def auth_headers() -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login", data={"username": USER[0], "password": USER[1]}
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def make_frame(rows: int = 70, start: float = 10.0, step: float = 0.1) -> pd.DataFrame:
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
    """Stand-in cache returning preset frames keyed by code."""

    def __init__(self, frames: dict[str, pd.DataFrame | None]) -> None:
        self._frames = frames

    async def get(self, codes, freq):  # noqa: ARG002 - freq unused in stub
        return {code: self._frames.get(code) for code in codes}


# --- Tools ----------------------------------------------------------------


async def test_compute_indicator_per_code_no_data():
    ctx = ToolContext(
        owned={"510300": "沪深300"}, cache=FakeCache({"510300": make_frame()})
    )
    out = await _compute_indicator(
        ctx, ["510300", "999999"], indicator="sma", period=5
    )
    assert out["510300"]["indicator"] == "sma"
    assert out["510300"]["value"] is not None
    # A code with no data is reported per-code without aborting the call.
    assert out["999999"]["error"] == "no data available"


async def test_tools_analyze_explicit_non_owned_code():
    # 方案C: a code the user names that is not in their instruments is still
    # analyzed when market data is available.
    ctx = ToolContext(owned={"510300": "沪深300"}, cache=FakeCache({"AAPL": make_frame()}))
    klines = await _get_klines(ctx, ["AAPL"], bars=3)
    assert "error" not in klines["AAPL"]
    assert klines["AAPL"]["bars"] == 3
    indicator = await _compute_indicator(ctx, ["AAPL"], indicator="sma", period=5)
    assert indicator["AAPL"]["value"] is not None


async def test_compute_indicator_invalid_args_raise():
    ctx = ToolContext(owned={"510300": "x"}, cache=FakeCache({"510300": make_frame()}))
    with pytest.raises(ToolError):
        await _compute_indicator(ctx, ["510300"], indicator="bogus", period=5)
    with pytest.raises(ToolError):
        await _compute_indicator(ctx, [], indicator="sma", period=5)


async def test_compute_indicator_insufficient_data():
    ctx = ToolContext(
        owned={"510300": "x"}, cache=FakeCache({"510300": make_frame(rows=3)})
    )
    out = await _compute_indicator(ctx, ["510300"], indicator="sma", period=20)
    assert out["510300"]["error"] == "insufficient data"


async def test_get_klines_tail():
    ctx = ToolContext(
        owned={"510300": "沪深300"}, cache=FakeCache({"510300": make_frame()})
    )
    out = await _get_klines(ctx, ["510300"], bars=5)
    assert out["510300"]["bars"] == 5
    assert len(out["510300"]["recent"]) == 5
    assert "latest_close" in out["510300"]


async def test_get_quant_score_insufficient_and_no_data():
    ctx = ToolContext(
        owned={"510300": "x"}, cache=FakeCache({"510300": make_frame(rows=10)})
    )
    out = await _get_quant_score(ctx, ["510300", "888"])
    assert out["510300"]["error"] == "insufficient data"
    assert out["888"]["error"] == "no data available"


# --- Cache ----------------------------------------------------------------


async def test_cache_fetches_each_pair_once():
    calls: list[tuple] = []

    class FakeProvider:
        def fetch(self, codes, bars, freq):
            calls.append((tuple(codes), freq))
            return {c: make_frame() for c in codes}, []

    cache = MarketDataCache(provider=FakeProvider())
    await cache.get(["510300"], "1d")
    await cache.get(["510300"], "1d")  # served from memory
    assert len(calls) == 1
    await cache.get(["510300"], "2h")  # different freq -> new fetch
    assert len(calls) == 2


# --- LLM client adapters --------------------------------------------------


def test_render_tools_per_protocol():
    specs = tool_specs()
    openai = render_tools(OPENAI, specs)
    assert openai[0]["type"] == "function"
    assert "parameters" in openai[0]["function"]
    anthropic = render_tools(ANTHROPIC, specs)
    assert "input_schema" in anthropic[0]
    assert "name" in anthropic[0]


def test_turn_conversion():
    call = ToolCall(id="c1", name="get_klines", arguments={"codes": ["510300"]})
    turns = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
        {"role": "assistant_tool_calls", "tool_calls": [call]},
        {"role": "tool_results", "results": [{"id": "c1", "name": "get_klines", "content": "{}"}]},
    ]
    openai = _to_openai_messages(turns)
    assert openai[0]["role"] == "system"
    assert openai[2]["tool_calls"][0]["function"]["name"] == "get_klines"
    assert openai[3]["role"] == "tool" and openai[3]["tool_call_id"] == "c1"

    system, msgs = _to_anthropic(turns)
    assert system == "sys"
    assert msgs[1]["content"][0]["type"] == "tool_use"
    assert msgs[2]["content"][0]["type"] == "tool_result"


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload
        self.is_success = True

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):  # noqa: A002
        return _FakeResp(self._payload)


def _provider(protocol: str):
    from types import SimpleNamespace

    return SimpleNamespace(
        protocol=protocol,
        base_url="https://api.test/v1",
        api_key="secret",
        model="m",
        temperature=0.5,
        system_prompt="",
    )


async def test_chat_parses_openai_tool_calls(monkeypatch):
    payload = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "t1",
                            "function": {
                                "name": "get_klines",
                                "arguments": '{"codes": ["510300"]}',
                            },
                        }
                    ],
                }
            }
        ]
    }
    monkeypatch.setattr(llm_client.httpx, "AsyncClient", lambda **kw: _FakeClient(payload))
    result = await llm_client.chat(_provider(OPENAI), [{"role": "user", "content": "hi"}], tool_specs())
    assert isinstance(result, ChatResult)
    assert result.tool_calls[0].name == "get_klines"
    assert result.tool_calls[0].arguments == {"codes": ["510300"]}


async def test_chat_parses_anthropic_tool_use(monkeypatch):
    payload = {
        "content": [
            {"type": "text", "text": "hi"},
            {"type": "tool_use", "id": "t1", "name": "get_klines", "input": {"codes": ["510300"]}},
        ]
    }
    monkeypatch.setattr(llm_client.httpx, "AsyncClient", lambda **kw: _FakeClient(payload))
    result = await llm_client.chat(_provider(ANTHROPIC), [{"role": "user", "content": "hi"}], tool_specs())
    assert result.text == "hi"
    assert result.tool_calls[0].arguments == {"codes": ["510300"]}


class _FakeStreamResp:
    def __init__(self, lines):
        self._lines = lines
        self.is_success = True
        self.status_code = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeStreamClient:
    def __init__(self, lines):
        self._lines = lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url, headers=None, json=None):  # noqa: A002
        return _FakeStreamResp(self._lines)


async def test_stream_chat_openai_deltas(monkeypatch):
    lines = [
        'data: {"choices":[{"delta":{"content":"Hel"}}]}',
        'data: {"choices":[{"delta":{"content":"lo"}}]}',
        "data: [DONE]",
    ]
    monkeypatch.setattr(llm_client.httpx, "AsyncClient", lambda **kw: _FakeStreamClient(lines))
    out = "".join([t async for t in llm_client.stream_chat(_provider(OPENAI), [])])
    assert out == "Hello"


# --- Agent loop -----------------------------------------------------------


async def test_agent_runs_tool_then_streams(monkeypatch):
    from types import SimpleNamespace

    from langchain_core.messages import AIMessage, AIMessageChunk

    import app.services.ai_insight.graph as graph_mod

    class FakeModel:
        def __init__(self):
            self.n = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.n += 1
            if self.n == 1:
                return AIMessage(
                    content="",
                    tool_calls=[{"name": "get_klines", "args": {"codes": ["510300"]}, "id": "t1"}],
                )
            return AIMessage(content="done")

        async def astream(self, messages):
            for token in ("结", "论"):
                yield AIMessageChunk(content=token)

    fake = FakeModel()
    monkeypatch.setattr(
        graph_mod,
        "make_chat_model",
        lambda provider, *, max_tokens, tools=None, stream_usage=False, max_retries=6: fake,
    )

    cache = MarketDataCache.__new__(MarketDataCache)
    cache._cache = {}
    cache._provider = SimpleNamespace(fetch=lambda c, b, f: ({k: make_frame() for k in c}, []))

    events = [
        e
        async for e in agent_mod.run_agent(
            provider=SimpleNamespace(system_prompt="", protocol="openai"),
            owned={"510300": "沪深300"},
            cache=cache,
            messages=[{"role": "user", "content": "分析"}],
            max_tool_rounds=4,
            tool_timeout=5.0,
            max_tokens=2048,
        )
    ]
    names = [e["event"] for e in events]
    assert "tool_call" in names
    assert "tool_result" in names
    assert "token" in names
    assert names[-1] == "done"
    assert "".join(e["data"]["text"] for e in events if e["event"] == "token") == "结论"


# --- API ------------------------------------------------------------------


def _create_instrument() -> int:
    h = auth_headers()
    resp = client.post(
        "/api/v1/instruments",
        json={"type": "etf", "code": "510300", "name": "沪深300"},
        headers=h,
    )
    return resp.json()["id"]


def test_ai_analysis_requires_auth():
    resp = client.post("/api/v1/analysis/ai", json={"instrument_ids": [1], "messages": []})
    assert resp.status_code == 401


def test_ai_analysis_no_provider(monkeypatch):
    from app.api import analysis as analysis_api
    from app.crud.exceptions import ValidationError

    async def boom(session, provider_id=None):
        raise ValidationError("No usable LLM provider is configured")

    monkeypatch.setattr(analysis_api, "resolve_provider", boom)
    inst_id = _create_instrument()
    resp = client.post(
        "/api/v1/analysis/ai",
        json={"instrument_ids": [inst_id], "messages": []},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


def test_ai_analysis_no_valid_instruments(monkeypatch):
    from types import SimpleNamespace

    from app.api import analysis as analysis_api

    async def ok(session, provider_id=None):
        return SimpleNamespace(system_prompt="", protocol="openai")

    monkeypatch.setattr(analysis_api, "resolve_provider", ok)
    resp = client.post(
        "/api/v1/analysis/ai",
        json={"instrument_ids": [999999], "messages": []},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


def test_ai_analysis_empty_scope_no_instruments(monkeypatch):
    from types import SimpleNamespace

    from app.api import analysis as analysis_api

    async def ok(session, provider_id=None):
        return SimpleNamespace(system_prompt="", protocol="openai")

    monkeypatch.setattr(analysis_api, "resolve_provider", ok)
    # No instruments selected AND user owns none -> 422.
    resp = client.post(
        "/api/v1/analysis/ai",
        json={"instrument_ids": [], "messages": []},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


def test_ai_analysis_defaults_to_all_owned(monkeypatch):
    from types import SimpleNamespace

    from app.api import analysis as analysis_api

    captured: dict = {}

    async def ok(session, provider_id=None):
        return SimpleNamespace(system_prompt="", protocol="openai")

    async def fake_agent(**kwargs):
        captured.update(kwargs)
        yield {"event": "done", "data": {"rounds": 0, "tools_used": []}}

    monkeypatch.setattr(analysis_api, "resolve_provider", ok)
    monkeypatch.setattr(analysis_api, "run_agent", fake_agent)
    _create_instrument()
    # Empty instrument_ids -> backend scopes to every owned instrument.
    resp = client.post(
        "/api/v1/analysis/ai",
        json={"instrument_ids": [], "messages": [{"role": "user", "content": "hi"}]},
        headers=auth_headers(),
    )
    assert resp.status_code == 200
    assert captured["owned"] == {"510300": "沪深300"}


def test_ai_analysis_streams_events(monkeypatch):
    from types import SimpleNamespace

    from app.api import analysis as analysis_api

    async def ok(session, provider_id=None):
        return SimpleNamespace(system_prompt="", protocol="openai")

    async def fake_agent(**kwargs):
        yield {"event": "token", "data": {"text": "你好"}}
        yield {"event": "done", "data": {"rounds": 1, "tools_used": []}}

    monkeypatch.setattr(analysis_api, "resolve_provider", ok)
    monkeypatch.setattr(analysis_api, "run_agent", fake_agent)
    inst_id = _create_instrument()
    resp = client.post(
        "/api/v1/analysis/ai",
        json={"instrument_ids": [inst_id], "messages": [{"role": "user", "content": "hi"}]},
        headers=auth_headers(),
    )
    assert resp.status_code == 200
    body = resp.text
    assert "event: token" in body
    assert "event: done" in body
    assert json.loads(body.split("event: token\ndata: ")[1].split("\n\n")[0])["text"] == "你好"


@pytest.mark.parametrize("how", ["done", "error", "drop"])
async def test_ai_analysis_stream_always_closes_its_cache(monkeypatch, how):
    """The SSE generator's ``finally`` closes the request cache on a normal end, an error inside the
    stream, and a client drop (Starlette closes the body iterator)."""
    import asyncio
    from types import SimpleNamespace

    from app.api import analysis as analysis_api
    from app.core.database import async_session
    from app.crud.user import get_user_by_username
    from app.models.instrument import Instrument

    closed: list[str] = []

    class SpyCache:
        async def aclose(self):
            closed.append(how)

    async def ok(session, provider_id=None):
        return SimpleNamespace(system_prompt="", protocol="openai")

    async def fake_agent(**kwargs):
        assert isinstance(kwargs["cache"], SpyCache)
        yield {"event": "token", "data": {"text": "你好"}}
        if how == "error":
            raise RuntimeError("agent blew up")
        if how == "drop":
            await asyncio.Event().wait()                      # the client leaves while this waits
        yield {"event": "done", "data": {"rounds": 1, "tools_used": []}}

    monkeypatch.setattr(analysis_api, "MarketDataCache", SpyCache)
    monkeypatch.setattr(analysis_api, "resolve_provider", ok)
    monkeypatch.setattr(analysis_api, "run_agent", fake_agent)
    async with async_session() as db:
        user = await get_user_by_username(db, USER[0])
        db.add(Instrument(user_id=user.id, type="etf", code="510300", name="沪深300"))
        await db.commit()
        body = analysis_api.AiAnalysisRequest(instrument_ids=[], messages=[{"role": "user", "content": "hi"}])
        resp = await analysis_api.ai_analysis(body, db=db, user=user)
        stream = resp.body_iterator
        assert "event: conversation" in await anext(stream)
        assert "event: token" in await anext(stream)
        assert closed == []
        if how == "done":
            assert "event: done" in await anext(stream)
            with pytest.raises(StopAsyncIteration):
                await anext(stream)
        elif how == "error":
            with pytest.raises(RuntimeError, match="blew up"):
                await anext(stream)
        else:
            pending = asyncio.ensure_future(anext(stream))
            await asyncio.sleep(0.01)
            pending.cancel()                                   # the server cancels the send on disconnect
            with pytest.raises(asyncio.CancelledError):
                await pending
            await stream.aclose()
    assert closed == [how]
