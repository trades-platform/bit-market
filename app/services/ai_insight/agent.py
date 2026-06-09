"""Agentic orchestration for AI instrument insight.

Seeds a system message describing the caller's instruments and the available
tools, then runs a bounded loop: ask the model (non-streaming, with tools) →
execute any requested tools → feed results back → repeat, until the model is
ready to answer or the round cap is hit. The final answer is then streamed.

The loop yields structured events (status / tool_call / tool_result / token /
error / done) that the API layer serializes as SSE frames.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator

from app.crud.llm_provider import ResolvedProvider
from app.services import llm_client
from app.services.ai_insight.cache import MarketDataCache
from app.services.ai_insight.tools import REGISTRY, ToolContext, ToolError, tool_specs

_DEFAULT_QUESTION = "请分析我选择的标的当前的趋势与状态。"

_SYSTEM_GUIDANCE = (
    "你是一名严谨的金融行情分析助手。下列是用户持有的标的（含名称与代码）。"
    "默认从这些标的中挑选与问题相关的进行分析；如果用户在问题中明确给出了其他市场代码，"
    "你也可以用工具分析那些代码（此时以代码本身作为名称）。"
    "可调用提供的只读工具按需获取数据：根据问题选择合适的工具与参数"
    "（例如要看 MA60 就用 compute_indicator 且 period=60），不要获取无关数据。"
    "得到数据后用简洁、专业、通俗的中文给出结论；若某代码取不到数据，请如实说明。"
)


def _build_seed_turns(
    provider: ResolvedProvider, owned: dict[str, str], messages: list[dict]
) -> list[dict]:
    instrument_lines = "\n".join(f"- {code} ({name})" for code, name in owned.items())
    system = _SYSTEM_GUIDANCE
    if provider.system_prompt:
        system = f"{provider.system_prompt}\n\n{system}"
    system = f"{system}\n\n当前可分析的标的：\n{instrument_lines}"

    turns: list[dict] = [{"role": "system", "content": system}]
    has_user = False
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            turns.append({"role": role, "content": content})
            if role == "user":
                has_user = True
    if not has_user:
        turns.append({"role": "user", "content": _DEFAULT_QUESTION})
    return turns


async def _execute_tool(
    name: str, arguments: dict[str, Any], ctx: ToolContext, timeout: float
) -> dict[str, Any]:
    spec = REGISTRY.get(name)
    if spec is None:
        return {"error": f"unknown tool '{name}'"}
    try:
        return await asyncio.wait_for(spec.executor(ctx, **arguments), timeout=timeout)
    except ToolError as exc:
        return {"error": str(exc)}
    except asyncio.TimeoutError:
        return {"error": "tool execution timed out"}
    except Exception as exc:  # defensive: a tool must never break the loop
        return {"error": f"tool failed: {type(exc).__name__}"}


async def run_agent(
    *,
    provider: ResolvedProvider,
    owned: dict[str, str],
    cache: MarketDataCache,
    messages: list[dict],
    max_tool_rounds: int,
    tool_timeout: float,
) -> AsyncIterator[dict]:
    """Drive the agentic loop, yielding structured events."""
    ctx = ToolContext(owned=owned, cache=cache)
    specs = tool_specs()
    turns = _build_seed_turns(provider, owned, messages)

    tools_used: list[str] = []
    rounds = 0
    ready_to_answer = False
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    has_usage = False

    def _add_usage(usage: dict[str, int] | None) -> None:
        nonlocal has_usage
        if not usage:
            return
        has_usage = True
        for key in usage_total:
            usage_total[key] += int(usage.get(key) or 0)

    while rounds < max_tool_rounds:
        rounds += 1
        yield {"event": "status", "data": {"phase": "thinking", "round": rounds}}
        try:
            result = await llm_client.chat(provider, turns, specs)
        except llm_client.LlmError as exc:
            yield {"event": "error", "data": {"message": str(exc)}}
            return

        _add_usage(result.usage)
        if not result.tool_calls:
            ready_to_answer = True
            break

        turns.append({"role": "assistant_tool_calls", "tool_calls": result.tool_calls})
        tool_results = []
        for call in result.tool_calls:
            tools_used.append(call.name)
            yield {
                "event": "tool_call",
                "data": {"name": call.name, "arguments": call.arguments},
            }
            output = await _execute_tool(call.name, call.arguments, ctx, tool_timeout)
            yield {
                "event": "tool_result",
                "data": {"name": call.name, "ok": "error" not in output},
            }
            tool_results.append(
                {
                    "id": call.id,
                    "name": call.name,
                    "content": json.dumps(output, ensure_ascii=False),
                }
            )
        turns.append({"role": "tool_results", "results": tool_results})

    if not ready_to_answer:
        # Round cap hit while still requesting tools: nudge a final answer.
        turns.append(
            {
                "role": "user",
                "content": "已达到工具调用上限，请根据已获取的数据直接给出结论。",
            }
        )

    yield {"event": "status", "data": {"phase": "finalizing"}}
    answer_usage: dict[str, int] = {}
    try:
        async for token in llm_client.stream_chat(provider, turns, usage_sink=answer_usage):
            yield {"event": "token", "data": {"text": token}}
    except llm_client.LlmError as exc:
        yield {"event": "error", "data": {"message": str(exc)}}
        return
    _add_usage(answer_usage)

    yield {
        "event": "done",
        "data": {
            "rounds": rounds,
            "tools_used": tools_used,
            "usage": dict(usage_total) if has_usage else None,
        },
    }
