"""LangGraph state graph for AI instrument insight.

The graph runs explicit stages ``plan -> fetch -> synthesize -> (review) ->
finalize``. ``review`` runs only in ``deep`` mode. Tool calls are executed
through the existing owner-scoped registry (not LangChain tool nodes), and every
stage emits the app's SSE event shapes via LangGraph's custom stream writer, so
the API layer and frontend are unchanged.

Termination is guaranteed: an internal round cap and the per-request budgets
(total tool calls, total codes, wall-clock) stop the tool phase, and the compiled
graph runs under a ``recursion_limit``.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Annotated, Any, TypedDict

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from app.services.ai_insight.chat_model import (
    _MAX_RETRIES,
    make_chat_model,
    select_tools,
    tool_schemas,
)
from app.services.ai_insight.tools import REGISTRY, ToolContext, ToolError, tool_specs

#: Bounds graph step transitions as a last-resort guard against runaway configs.
RECURSION_LIMIT = 25

_DEFAULT_QUESTION = "请分析我选择的标的当前的趋势与状态。"

_SYSTEM_GUIDANCE = (
    "你是一名严谨的金融行情分析助手，服务于个人投资者。\n\n"
    "【分析范围】优先从用户持有的标的中挑选与问题相关的进行分析；"
    "若用户在问题中明确给出了其他市场代码，也可分析这些代码（此时以代码本身作为名称）。"
    "不要分析与问题无关的标的。\n\n"
    "【数据获取】只能通过提供的只读工具获取数据，不得凭空编造行情。"
    "按问题选择最合适的工具与参数，只取必要数据；可一次传入多个代码批量获取；"
    "趋势与均线邻近优先用预计算的 list_trend_states / list_ma_proximity_states。\n"
    "当问题涉及用户自己的分组、自选、持仓或组合结构时（例如“我有哪些分组”“ETF 全部分组”"
    "“我的持仓”），必须调用 list_groups / list_holdings 获取真实数据，不要凭记忆作答。\n\n"
    "【输出要求】基于工具返回的数据，用简洁、专业且通俗的中文给出结论，"
    "必要时说明依据（如指标数值、趋势方向）。若某代码取不到数据，请如实说明，不要臆测。"
    "你提供的是数据解读，不构成投资建议。"
)


class GraphState(TypedDict, total=False):
    """State threaded through the graph nodes."""

    messages: Annotated[list[BaseMessage], add_messages]
    mode: str
    tool_calls_made: int
    codes_used: int
    budget_stop: str | None


def _last_user_text(messages: list[dict]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user" and (msg.get("content") or "").strip():
            return str(msg["content"])
    return ""


def build_seed_messages(
    provider: Any, owned: dict[str, str], messages: list[dict]
) -> list[BaseMessage]:
    """Seed the LangChain message list: system guidance + prior turns."""
    instrument_lines = "\n".join(f"- {code} ({name})" for code, name in owned.items())
    system = _SYSTEM_GUIDANCE
    if getattr(provider, "system_prompt", ""):
        system = f"{provider.system_prompt}\n\n{system}"
    system = f"{system}\n\n当前可分析的标的：\n{instrument_lines}"

    turns: list[BaseMessage] = [SystemMessage(content=system)]
    has_user = False
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        if role == "user":
            turns.append(HumanMessage(content=content))
            has_user = True
        elif role == "assistant":
            turns.append(AIMessage(content=content))
    if not has_user:
        turns.append(HumanMessage(content=_DEFAULT_QUESTION))
    return turns


async def execute_tool(
    name: str, arguments: dict[str, Any], ctx: ToolContext, timeout: float
) -> dict[str, Any]:
    """Run one registry tool defensively; a tool must never break the graph."""
    spec = REGISTRY.get(name)
    if spec is None:
        return {"error": f"unknown tool '{name}'"}
    try:
        return await asyncio.wait_for(spec.executor(ctx, **arguments), timeout=timeout)
    except ToolError as exc:
        return {"error": str(exc)}
    except asyncio.TimeoutError:
        return {"error": "tool execution timed out"}
    except Exception as exc:  # defensive
        return {"error": f"tool failed: {type(exc).__name__}"}


def _chunk_text(chunk: Any) -> str:
    content = getattr(chunk, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def _reasoning_text(message: Any) -> str:
    """Best-effort intermediate reasoning that accompanies a tool-calling turn.

    Reasoning models expose their chain-of-thought either as ``reasoning_content``
    in ``additional_kwargs`` (OpenAI-compatible reasoning field) or as visible
    text content alongside the tool calls. Both are surfaced so the user can see
    why the model chose (or failed to choose) a tool.
    """
    kwargs = getattr(message, "additional_kwargs", None) or {}
    reason = kwargs.get("reasoning_content") or kwargs.get("reasoning") or ""
    text = _chunk_text(message)
    combined = "\n".join(part for part in (str(reason).strip(), text.strip()) if part)
    return combined.strip()


def _reasoning_chunk(chunk: Any) -> str:
    """Incremental reasoning delta from a streaming chunk (reasoning models)."""
    kwargs = getattr(chunk, "additional_kwargs", None) or {}
    delta = kwargs.get("reasoning_content") or kwargs.get("reasoning") or ""
    return str(delta) if delta else ""


def _cot_only(message: Any) -> str:
    """Only the separate chain-of-thought field, never the visible answer content.

    Used on a terminal (no-tool) turn so the model's answer is not echoed into the
    reasoning panel and then regenerated by ``finalize``.
    """
    kwargs = getattr(message, "additional_kwargs", None) or {}
    reason = kwargs.get("reasoning_content") or kwargs.get("reasoning") or ""
    return str(reason).strip()


def _n_codes(args: dict[str, Any]) -> int:
    codes = args.get("codes")
    return len(codes) if isinstance(codes, list) else 0


def _effective_codes(name: str, args: dict[str, Any], ctx: ToolContext) -> int | None:
    """Instruments a call will read: the tool's own count (e.g. a default owned scope) if it
    declares one, else the length of its ``codes`` argument. ``None`` when a declared count
    fails or is not a non-negative ``int`` (``bool`` excluded) -- the call is then refused."""
    spec = REGISTRY.get(name)
    if spec is None or spec.count_codes is None:
        return _n_codes(args)
    try:
        n = spec.count_codes(ctx, args)
    except Exception:  # noqa: BLE001 - a failing count refuses the call
        return None
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        return None
    return n


def _emit_usage(writer: Any, message: Any) -> None:
    """Forward a model turn's token usage as an internal ``usage`` stream event."""
    usage = getattr(message, "usage_metadata", None)
    if usage:
        writer({"event": "usage", "data": dict(usage)})


def build_graph(
    *,
    provider: Any,
    ctx: ToolContext,
    question: str,
    max_tool_rounds: int,
    tool_timeout: float,
    max_tokens: int,
    max_total_tool_calls: int,
    max_codes_across_calls: int,
    tool_wall_clock_seconds: float,
    max_retries: int = _MAX_RETRIES,
) -> Any:
    """Compile the plan/fetch/synthesize/review/finalize graph for one request."""
    specs = select_tools(question, tool_specs())
    bound_model = make_chat_model(
        provider, max_tokens=max_tokens, tools=tool_schemas(specs), max_retries=max_retries
    )
    plain_model = make_chat_model(
        provider, max_tokens=max_tokens, stream_usage=True, max_retries=max_retries
    )
    started_at = time.monotonic()

    async def _run_tool_calls(
        ai: AIMessage, calls_made: int, codes_used: int
    ) -> tuple[list[BaseMessage], int, int, str | None]:
        """Execute an AIMessage's tool calls under the budgets; emit SSE events."""
        writer = get_stream_writer()
        new: list[BaseMessage] = []
        stop: str | None = None
        for call in ai.tool_calls:
            name, args, call_id = call["name"], call.get("args", {}), call["id"]
            writer({"event": "tool_call", "data": {"name": name, "arguments": args}})
            n = None if calls_made >= max_total_tool_calls else _effective_codes(name, args, ctx)
            if calls_made >= max_total_tool_calls:
                stop = "tool_call_cap"
                out: dict[str, Any] = {
                    "error": "tool-call budget reached; answer from gathered data"
                }
            elif n is None:
                out = {"error": "could not count the instruments of this call; call refused"}
            elif codes_used + n > max_codes_across_calls:
                stop = "codes_cap"
                out = {"error": "code budget reached; answer from gathered data"}
            else:
                out = await execute_tool(name, args, ctx, tool_timeout)
                calls_made += 1
                codes_used += n
            writer(
                {
                    "event": "tool_result",
                    "data": {"name": name, "ok": "error" not in out, "result": out},
                }
            )
            new.append(
                ToolMessage(
                    content=json.dumps(out, ensure_ascii=False),
                    tool_call_id=call_id,
                    name=name,
                )
            )
        return new, calls_made, codes_used, stop

    async def plan(state: GraphState) -> dict:
        get_stream_writer()({"event": "status", "data": {"phase": "planning"}})
        return {}

    async def fetch(state: GraphState) -> dict:
        writer = get_stream_writer()
        conversation: list[BaseMessage] = list(state["messages"])
        appended: list[BaseMessage] = []
        calls_made = state.get("tool_calls_made", 0)
        codes_used = state.get("codes_used", 0)
        stop: str | None = None
        rounds = 0
        while rounds < max_tool_rounds:
            if time.monotonic() - started_at >= tool_wall_clock_seconds:
                stop = "wall_clock"
                break
            rounds += 1
            writer({"event": "status", "data": {"phase": "thinking", "round": rounds}})
            ai: AIMessage = await bound_model.ainvoke(conversation)
            conversation.append(ai)
            appended.append(ai)
            _emit_usage(writer, ai)
            if not ai.tool_calls:
                cot = _cot_only(ai)
                if cot:
                    writer({"event": "reasoning", "data": {"text": cot}})
                break
            thought = _reasoning_text(ai)
            if thought:
                writer({"event": "reasoning", "data": {"text": thought}})
            new, calls_made, codes_used, stop = await _run_tool_calls(
                ai, calls_made, codes_used
            )
            conversation.extend(new)
            appended.extend(new)
            if stop is not None:
                break
        if stop is not None:
            writer({"event": "status", "data": {"phase": "budget_reached", "reason": stop}})
        return {
            "messages": appended,
            "tool_calls_made": calls_made,
            "codes_used": codes_used,
            "budget_stop": stop,
        }

    async def synthesize(state: GraphState) -> dict:
        # When the tool phase stopped on a budget, nudge a direct conclusion.
        if state.get("budget_stop"):
            return {
                "messages": [
                    HumanMessage(content="已达到工具调用上限，请根据已获取的数据直接给出结论。")
                ]
            }
        return {}

    async def review(state: GraphState) -> dict:
        writer = get_stream_writer()
        writer({"event": "status", "data": {"phase": "reviewing"}})
        directive = HumanMessage(
            content=(
                "请审阅已获取的数据是否足以支撑结论；如仍缺少关键数据，可再调用一次工具补充，"
                "否则无需调用工具。"
            )
        )
        conversation = [*state["messages"], directive]
        appended: list[BaseMessage] = [directive]
        calls_made = state.get("tool_calls_made", 0)
        codes_used = state.get("codes_used", 0)
        stop = state.get("budget_stop")
        ai: AIMessage = await bound_model.ainvoke(conversation)
        appended.append(ai)
        _emit_usage(writer, ai)
        if ai.tool_calls and stop is None:
            thought = _reasoning_text(ai)
            if thought:
                writer({"event": "reasoning", "data": {"text": thought}})
            new, calls_made, codes_used, stop = await _run_tool_calls(
                ai, calls_made, codes_used
            )
            appended.extend(new)
        else:
            cot = _cot_only(ai)
            if cot:
                writer({"event": "reasoning", "data": {"text": cot}})
        return {
            "messages": appended,
            "tool_calls_made": calls_made,
            "codes_used": codes_used,
            "budget_stop": stop,
        }

    async def finalize(state: GraphState) -> dict:
        writer = get_stream_writer()
        writer({"event": "status", "data": {"phase": "finalizing"}})
        # Drop any trailing assistant draft so the model writes THE analysis from
        # the gathered data, instead of commenting on / affirming its own prior
        # turn. Tool results (ToolMessages) are kept as the evidence to reason over.
        msgs = list(state["messages"])
        while msgs and isinstance(msgs[-1], AIMessage):
            msgs.pop()
        msgs.append(
            HumanMessage(
                content=(
                    "请基于以上工具获取到的数据，直接输出对相关标的的分析结论——"
                    "不要评价、复述或称赞任何已有内容，直接给出你的分析。"
                )
            )
        )
        parts: list[str] = []
        usage: Any = None
        async for chunk in plain_model.astream(msgs):
            if getattr(chunk, "usage_metadata", None):
                usage = chunk.usage_metadata
            reason = _reasoning_chunk(chunk)
            if reason:
                writer({"event": "reasoning", "data": {"text": reason}})
            text = _chunk_text(chunk)
            if text:
                parts.append(text)
                writer({"event": "token", "data": {"text": text}})
        if usage:
            writer({"event": "usage", "data": dict(usage)})
        return {}

    def _route(state: GraphState) -> str:
        return "review" if state.get("mode") == "deep" else "finalize"

    graph = StateGraph(GraphState)
    graph.add_node("plan", plan)
    graph.add_node("fetch", fetch)
    graph.add_node("synthesize", synthesize)
    graph.add_node("review", review)
    graph.add_node("finalize", finalize)

    graph.add_edge(START, "plan")
    graph.add_edge("plan", "fetch")
    graph.add_edge("fetch", "synthesize")
    graph.add_conditional_edges(
        "synthesize", _route, {"review": "review", "finalize": "finalize"}
    )
    graph.add_edge("review", "finalize")
    graph.add_edge("finalize", END)
    return graph.compile()
