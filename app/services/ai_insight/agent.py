"""Agentic orchestration for AI instrument insight.

`run_agent` builds a per-request LangGraph state graph
(``plan -> fetch -> synthesize -> (review) -> finalize``) and drives it, mapping
the graph's custom stream events onto the app's SSE contract
(status / tool_call / tool_result / token / error / done). Tools execute through
the existing owner-scoped registry; the raw ``llm_client`` is no longer used for
chat (only for the connectivity probe).
"""

from __future__ import annotations

from typing import Any, AsyncIterator

from langgraph.errors import GraphRecursionError

from app.crud.llm_provider import ResolvedProvider
from app.services.ai_insight.cache import MarketDataCache
from app.services.ai_insight.chat_model import _MAX_RETRIES
from app.services.ai_insight.graph import (
    RECURSION_LIMIT,
    GraphState,
    build_graph,
    build_seed_messages,
)
from app.services.ai_insight.tools import ToolContext


def _last_user_text(messages: list[dict]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user" and isinstance(msg.get("content"), str):
            if msg["content"].strip():
                return msg["content"]
    return ""


def _error_event_message(exc: BaseException) -> str:
    """User-facing SSE error text for an unexpected agent failure.

    A provider rate limit (HTTP 429 / ``RateLimitError``) is common and
    self-correcting, so it gets a clear, actionable Chinese message instead of a
    raw exception class name. The provider SDKs already retry with backoff, so
    this only fires once even those retries are exhausted. Walks a short
    cause/context chain because LangChain may wrap the SDK error.
    """
    seen: BaseException | None = exc
    for _ in range(5):
        if seen is None:
            break
        if type(seen).__name__ == "RateLimitError" or getattr(seen, "status_code", None) == 429:
            return "请求频率超限（provider 限流），请稍后重试。"
        seen = seen.__cause__ or seen.__context__
    return f"分析失败: {type(exc).__name__}"


async def run_agent(
    *,
    provider: ResolvedProvider,
    owned: dict[str, str],
    cache: MarketDataCache,
    messages: list[dict],
    max_tool_rounds: int,
    tool_timeout: float,
    max_tokens: int,
    session: Any = None,
    user_id: int | None = None,
    max_total_tool_calls: int = 1_000_000,
    max_codes_across_calls: int = 1_000_000,
    tool_wall_clock_seconds: float = 1e12,
    mode: str = "quick",
    max_retries: int = _MAX_RETRIES,
) -> AsyncIterator[dict]:
    """Drive the analysis graph, yielding structured SSE events.

    ``mode`` (``quick`` | ``deep``) comes from the active conversation and selects
    whether the review stage runs. Budgets and the graph ``recursion_limit``
    guarantee termination: an exhausted budget or a tripped recursion guard ends
    the tool phase and produces a normal completion rather than an error stream.
    """
    ctx = ToolContext(owned=owned, cache=cache, session=session, user_id=user_id)
    try:
        graph = build_graph(
            provider=provider,
            ctx=ctx,
            question=_last_user_text(messages),
            max_tool_rounds=max_tool_rounds,
            tool_timeout=tool_timeout,
            max_tokens=max_tokens,
            max_total_tool_calls=max_total_tool_calls,
            max_codes_across_calls=max_codes_across_calls,
            tool_wall_clock_seconds=tool_wall_clock_seconds,
            max_retries=max_retries,
        )
    except ValueError as exc:
        yield {"event": "error", "data": {"message": str(exc)}}
        return

    init: GraphState = {
        "messages": build_seed_messages(provider, owned, messages),
        "mode": mode,
        "tool_calls_made": 0,
        "codes_used": 0,
        "budget_stop": None,
    }
    tools_used: list[str] = []
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    has_usage = False
    try:
        async for chunk in graph.astream(
            init, stream_mode="custom", config={"recursion_limit": RECURSION_LIMIT}
        ):
            if not isinstance(chunk, dict) or "event" not in chunk:
                continue
            if chunk["event"] == "usage":
                # Internal event: fold token usage into the final done frame.
                data = chunk["data"]
                usage_total["prompt_tokens"] += int(data.get("input_tokens") or 0)
                usage_total["completion_tokens"] += int(data.get("output_tokens") or 0)
                usage_total["total_tokens"] += int(data.get("total_tokens") or 0)
                has_usage = True
                continue
            if chunk["event"] == "tool_call":
                tools_used.append(chunk["data"].get("name"))
            yield chunk
    except GraphRecursionError:
        # Last-resort guard tripped: end the tool phase and complete normally
        # rather than erroring the stream.
        pass
    except Exception as exc:  # defensive: surface as an error event, not a 500.
        yield {"event": "error", "data": {"message": _error_event_message(exc)}}
        return

    yield {
        "event": "done",
        "data": {"tools_used": tools_used, "usage": dict(usage_total) if has_usage else None},
    }
