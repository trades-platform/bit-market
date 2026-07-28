"""Tests for the LangGraph AI insight rewrite: factory, routing, SSE, termination."""

from types import SimpleNamespace

import pandas as pd
import pytest
from langchain_core.messages import AIMessage, AIMessageChunk

import app.services.ai_insight.graph as graph_mod
from app.services.ai_insight import agent as agent_mod
from app.services.ai_insight.cache import MarketDataCache
from app.services.ai_insight.chat_model import make_chat_model, select_tools
from app.services.ai_insight.tools import tool_specs


def _provider(protocol: str):
    return SimpleNamespace(
        protocol=protocol,
        base_url="https://api.test/v1",
        api_key="secret",
        model="m",
        temperature=0.5,
        system_prompt="",
    )


def make_frame(rows: int = 60, start: float = 10.0, step: float = 0.1) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=rows, freq="D")
    close = [start + step * i for i in range(rows)]
    return pd.DataFrame(
        {"open": close, "high": close, "low": close, "close": close, "volume": [1.0] * rows},
        index=idx,
    )


def _cache():
    cache = MarketDataCache.__new__(MarketDataCache)
    cache._cache = {}
    cache._provider = SimpleNamespace(fetch=lambda c, b, f: ({k: make_frame() for k in c}, []))
    return cache


# --- Factory --------------------------------------------------------------


def test_factory_builds_openai_with_base_url_and_tools():
    model = make_chat_model(_provider("openai"), max_tokens=512, tools=None)
    assert type(model).__name__ == "ChatOpenAI"
    assert str(model.openai_api_base) == "https://api.test/v1"
    bound = make_chat_model(
        _provider("openai"),
        max_tokens=512,
        tools=[{"type": "function", "function": {"name": "get_klines", "parameters": {}}}],
    )
    assert type(bound).__name__ != "ChatOpenAI"  # a bound runnable, not the raw model


def test_factory_builds_anthropic():
    model = make_chat_model(_provider("anthropic"), max_tokens=512)
    assert type(model).__name__ == "ChatAnthropic"


def test_factory_unsupported_protocol_raises():
    with pytest.raises(ValueError):
        make_chat_model(_provider("gemini"), max_tokens=512)


def test_factory_sets_max_retries_for_rate_limit_resilience():
    # Both protocols must retry transient 429s with backoff rather than surfacing
    # RateLimitError on the first throttle during the graph's multi-call analysis.
    from app.services.ai_insight.chat_model import _MAX_RETRIES

    assert _MAX_RETRIES > 2
    assert make_chat_model(_provider("openai"), max_tokens=512).max_retries == _MAX_RETRIES
    assert make_chat_model(_provider("anthropic"), max_tokens=512).max_retries == _MAX_RETRIES


def test_planner_subsets_scope_tools():
    all_names = {s.name for s in tool_specs()}
    generic = {s.name for s in select_tools("分析下这几只票的趋势", tool_specs())}
    assert "list_holdings" not in generic and "list_groups" not in generic
    portfolio = {s.name for s in select_tools("我的持仓里哪些偏强", tool_specs())}
    assert "list_holdings" in portfolio
    assert generic < all_names


# --- Graph routing --------------------------------------------------------


class _RoutingModel:
    """Answers with no tool calls; records how many ainvoke turns ran."""

    def __init__(self):
        self.turns = 0

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        self.turns += 1
        return AIMessage(content="ok")

    async def astream(self, messages):
        yield AIMessageChunk(content="结论")


async def _run(monkeypatch, *, mode, model):
    monkeypatch.setattr(
        graph_mod,
        "make_chat_model",
        lambda provider, *, max_tokens, tools=None, stream_usage=False, max_retries=6: model,
    )
    return [
        e
        async for e in agent_mod.run_agent(
            provider=_provider("openai"),
            owned={"510300": "沪深300"},
            cache=_cache(),
            messages=[{"role": "user", "content": "分析"}],
            max_tool_rounds=3,
            tool_timeout=5.0,
            max_tokens=512,
            mode=mode,
        )
    ]


async def test_quick_mode_skips_review(monkeypatch):
    events = await _run(monkeypatch, mode="quick", model=_RoutingModel())
    phases = [e["data"].get("phase") for e in events if e["event"] == "status"]
    assert "reviewing" not in phases
    assert events[-1]["event"] == "done"


async def test_deep_mode_runs_review(monkeypatch):
    events = await _run(monkeypatch, mode="deep", model=_RoutingModel())
    phases = [e["data"].get("phase") for e in events if e["event"] == "status"]
    assert "reviewing" in phases
    assert events[-1]["event"] == "done"


async def test_missing_mode_defaults_quick(monkeypatch):
    # run_agent's mode default is quick; omit it entirely.
    model = _RoutingModel()
    monkeypatch.setattr(
        graph_mod,
        "make_chat_model",
        lambda provider, *, max_tokens, tools=None, stream_usage=False, max_retries=6: model,
    )
    events = [
        e
        async for e in agent_mod.run_agent(
            provider=_provider("openai"),
            owned={"510300": "沪深300"},
            cache=_cache(),
            messages=[{"role": "user", "content": "分析"}],
            max_tool_rounds=3,
            tool_timeout=5.0,
            max_tokens=512,
        )
    ]
    phases = [e["data"].get("phase") for e in events if e["event"] == "status"]
    assert "reviewing" not in phases


async def test_run_agent_threads_max_retries_to_model(monkeypatch):
    # A custom max_retries must flow run_agent -> build_graph -> make_chat_model.
    captured: dict = {}

    def fake_make_chat_model(
        provider, *, max_tokens, tools=None, stream_usage=False, max_retries=6
    ):
        captured["max_retries"] = max_retries
        return _RoutingModel()

    monkeypatch.setattr(graph_mod, "make_chat_model", fake_make_chat_model)
    events = [
        e
        async for e in agent_mod.run_agent(
            provider=_provider("openai"),
            owned={"510300": "沪深300"},
            cache=_cache(),
            messages=[{"role": "user", "content": "分析"}],
            max_tool_rounds=2,
            tool_timeout=5.0,
            max_tokens=512,
            max_retries=9,
        )
    ]
    assert captured["max_retries"] == 9
    assert events[-1]["event"] == "done"


# --- SSE mapping ----------------------------------------------------------


async def test_sse_event_shapes(monkeypatch):
    class ToolThenAnswer:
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
            return AIMessage(content="ok")

        async def astream(self, messages):
            yield AIMessageChunk(content="结")
            yield AIMessageChunk(content="论")

    events = await _run(monkeypatch, mode="quick", model=ToolThenAnswer())
    names = [e["event"] for e in events]
    assert names[0] == "status"
    for name in ("tool_call", "tool_result", "token", "done"):
        assert name in names
    assert names[-1] == "done"
    tool_call = next(e for e in events if e["event"] == "tool_call")
    assert tool_call["data"]["name"] == "get_klines"
    assert tool_call["data"]["arguments"] == {"codes": ["510300"]}


async def test_reasoning_and_tool_result_payload(monkeypatch):
    class ReasoningModel:
        def __init__(self):
            self.n = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.n += 1
            if self.n == 1:
                return AIMessage(
                    content="",
                    additional_kwargs={"reasoning_content": "先看看最近的K线"},
                    tool_calls=[{"name": "get_klines", "args": {"codes": ["510300"]}, "id": "t1"}],
                )
            return AIMessage(content="ok")

        async def astream(self, messages):
            yield AIMessageChunk(content="结论")

    events = await _run(monkeypatch, mode="quick", model=ReasoningModel())
    reasoning = [e for e in events if e["event"] == "reasoning"]
    assert reasoning and "先看看" in reasoning[0]["data"]["text"]
    tool_result = next(e for e in events if e["event"] == "tool_result")
    assert "result" in tool_result["data"]
    assert tool_result["data"]["result"]["510300"]  # the executed tool's payload


async def test_usage_folded_into_done(monkeypatch):
    class UsageModel:
        def __init__(self):
            self.n = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.n += 1
            return AIMessage(
                content="",
                tool_calls=[{"name": "get_klines", "args": {"codes": ["510300"]}, "id": "t1"}]
                if self.n == 1
                else [],
                usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            )

        async def astream(self, messages):
            chunk = AIMessageChunk(content="结论")
            chunk.usage_metadata = {"input_tokens": 8, "output_tokens": 4, "total_tokens": 12}
            yield chunk

    events = await _run(monkeypatch, mode="quick", model=UsageModel())
    done = events[-1]
    assert done["event"] == "done"
    # Two fetch turns (15 + 15) + finalize (12) folded together; not streamed out.
    assert done["data"]["usage"]["total_tokens"] == 42
    assert all(e["event"] != "usage" for e in events)


async def test_runtime_error_yields_error_event(monkeypatch):
    class Boom:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            raise RuntimeError("upstream down")

        async def astream(self, messages):
            yield AIMessageChunk(content="")

    events = await _run(monkeypatch, mode="quick", model=Boom())
    assert any(e["event"] == "error" for e in events)
    assert all(e["event"] != "done" for e in events)


def test_error_event_message_maps_rate_limit_to_friendly_text():
    # Detected by class name...
    class RateLimitError(Exception):
        pass

    msg = agent_mod._error_event_message(RateLimitError("429 Too Many Requests"))
    assert "频率超限" in msg
    assert "RateLimitError" not in msg

    # ...and by status_code 429 even under a different name and wrapped in a cause.
    class ProviderError(Exception):
        status_code = 429

    wrapped = RuntimeError("boom")
    wrapped.__cause__ = ProviderError("rate limited")
    assert "频率超限" in agent_mod._error_event_message(wrapped)

    # A generic error keeps its class name so unrelated failures stay diagnosable.
    assert agent_mod._error_event_message(RuntimeError("down")) == "分析失败: RuntimeError"


async def test_rate_limit_error_yields_friendly_event(monkeypatch):
    class RateLimitError(Exception):
        status_code = 429

    class Throttled:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            raise RateLimitError("429 Too Many Requests")

        async def astream(self, messages):
            yield AIMessageChunk(content="")

    events = await _run(monkeypatch, mode="quick", model=Throttled())
    error = next(e for e in events if e["event"] == "error")
    assert "频率超限" in error["data"]["message"]
    assert all(e["event"] != "done" for e in events)


# --- Termination ----------------------------------------------------------


async def test_recursion_limit_finalizes_without_error(monkeypatch):
    from langgraph.errors import GraphRecursionError

    async def boom_astream(*args, **kwargs):
        raise GraphRecursionError("limit")
        yield  # pragma: no cover - makes this an async generator

    class _Graph:
        def astream(self, *args, **kwargs):
            return boom_astream()

    # agent.py imports build_graph by name, so patch its reference.
    monkeypatch.setattr(agent_mod, "build_graph", lambda **kwargs: _Graph())
    events = [
        e
        async for e in agent_mod.run_agent(
            provider=_provider("openai"),
            owned={"510300": "x"},
            cache=_cache(),
            messages=[{"role": "user", "content": "分析"}],
            max_tool_rounds=3,
            tool_timeout=5.0,
            max_tokens=512,
        )
    ]
    # Guard tripped: a normal done, never an error.
    assert events[-1]["event"] == "done"
    assert all(e["event"] != "error" for e in events)
