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
import time
from typing import Any, AsyncIterator

from app.crud.llm_provider import ResolvedProvider
from app.services import llm_client
from app.services.ai_insight.cache import MarketDataCache
from app.services.ai_insight.tools import REGISTRY, ToolContext, ToolError, tool_specs

_DEFAULT_QUESTION = "请分析我选择的标的当前的趋势与状态。"

_SYSTEM_GUIDANCE = (
    "你是一名严谨的金融行情分析助手，服务于个人投资者。\n\n"
    "【分析范围】优先从用户持有的标的中挑选与问题相关的进行分析；"
    "若用户在问题中明确给出了其他市场代码，也可分析这些代码（此时以代码本身作为名称）。"
    "不要分析与问题无关的标的。\n\n"
    "【数据获取】只能通过提供的只读工具获取数据，不得凭空编造行情：\n"
    "- get_quant_score：整体趋势评分、趋势象限与 MA20/MA60 快照，适合先看大局；\n"
    "- compute_indicator：单个指标最新值，支持 ma_angle 与 sma，需指定 period 与 freq"
    "（如看 MA60 用 indicator=sma、period=60）；\n"
    "- get_klines：最近 OHLCV 行情尾段，用于观察近期价格走势。\n"
    "按问题选择最合适的工具与参数，只取必要数据；可一次传入多个代码批量获取。\n\n"
    "【输出要求】基于工具返回的数据，用简洁、专业且通俗的中文给出结论，"
    "必要时说明依据（如指标数值、趋势方向）。若某代码取不到数据，请如实说明，不要臆测。"
    "你提供的是数据解读，不构成投资建议。"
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
    max_tokens: int,
    session: Any = None,
    user_id: int | None = None,
    max_total_tool_calls: int = 1_000_000,
    max_codes_across_calls: int = 1_000_000,
    tool_wall_clock_seconds: float = 1e12,
) -> AsyncIterator[dict]:
    """Drive the agentic loop, yielding structured events.

    Per-request budgets (``max_total_tool_calls`` / ``max_codes_across_calls`` /
    ``tool_wall_clock_seconds``) bound the tool phase across the whole request in
    addition to ``max_tool_rounds``; when any is exhausted the loop stops calling
    tools and proceeds to a final answer without erroring.
    """
    ctx = ToolContext(owned=owned, cache=cache, session=session, user_id=user_id)
    specs = tool_specs()
    turns = _build_seed_turns(provider, owned, messages)

    tools_used: list[str] = []
    rounds = 0
    ready_to_answer = False
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    has_usage = False

    # Per-request budget counters.
    tool_calls_made = 0
    codes_used = 0
    started_at = time.monotonic()
    budget_stop: str | None = None

    def _add_usage(usage: dict[str, int] | None) -> None:
        nonlocal has_usage
        if not usage:
            return
        has_usage = True
        for key in usage_total:
            usage_total[key] += int(usage.get(key) or 0)

    while rounds < max_tool_rounds:
        if time.monotonic() - started_at >= tool_wall_clock_seconds:
            budget_stop = "wall_clock"
            break
        rounds += 1
        yield {"event": "status", "data": {"phase": "thinking", "round": rounds}}
        try:
            result = await llm_client.chat(provider, turns, specs, max_tokens=max_tokens)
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
            codes_arg = call.arguments.get("codes")
            n_codes = len(codes_arg) if isinstance(codes_arg, list) else 0
            if tool_calls_made >= max_total_tool_calls:
                budget_stop = "tool_call_cap"
                output = {
                    "error": "tool-call budget reached; stop calling tools and "
                    "answer from the data already gathered"
                }
            elif codes_used + n_codes > max_codes_across_calls:
                budget_stop = "codes_cap"
                output = {
                    "error": "code budget reached; stop calling tools and answer "
                    "from the data already gathered"
                }
            else:
                output = await _execute_tool(call.name, call.arguments, ctx, tool_timeout)
                tool_calls_made += 1
                codes_used += n_codes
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
        if budget_stop is not None:
            break

    if budget_stop is not None:
        yield {"event": "status", "data": {"phase": "budget_reached", "reason": budget_stop}}

    if not ready_to_answer:
        # Round cap or budget hit while still requesting tools: nudge a final answer.
        turns.append(
            {
                "role": "user",
                "content": "已达到工具调用上限，请根据已获取的数据直接给出结论。",
            }
        )

    yield {"event": "status", "data": {"phase": "finalizing"}}
    answer_usage: dict[str, int] = {}
    try:
        async for token in llm_client.stream_chat(
            provider, turns, usage_sink=answer_usage, max_tokens=max_tokens
        ):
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
