"""Model-agnostic LangChain chat-model factory for the AI insight graph.

`make_chat_model` maps a resolved provider to a LangChain chat model by protocol
(`openai` -> ChatOpenAI, `anthropic` -> ChatAnthropic), each configured with the
provider's base URL, per-request API key, model and temperature, so downstream
graph code never depends on the protocol. Tools are bound with the same
OpenAI-style function schemas the registry already renders; LangChain normalizes
them for each protocol.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain_anthropic import ChatAnthropic
from langchain_openai import ChatOpenAI

from app.services import llm_client
from app.services.ai_insight.tools import ToolSpec

if TYPE_CHECKING:
    from app.crud.llm_provider import ResolvedProvider

OPENAI = "openai"
ANTHROPIC = "anthropic"

#: Retries for transient provider failures (HTTP 429 rate limits, 5xx, dropped
#: connections). The OpenAI/Anthropic SDKs back off exponentially and honor any
#: ``Retry-After`` header, so a higher ceiling lets a burst of tool-calling rounds
#: ride out a per-minute rate limit instead of surfacing ``RateLimitError`` to the
#: user. The SDK defaults (2) are too few for the graph's multi-call analysis.
_MAX_RETRIES = 6

#: Scope tools are only relevant when the question is about the user's own
#: holdings / groups; the planner drops them otherwise.
_SCOPE_TOOLS = {"list_groups", "list_holdings"}
_SCOPE_KEYWORDS = (
    "持仓", "持有", "仓位", "分组", "组合", "自选", "portfolio", "holding", "group",
)


def make_chat_model(
    provider: "ResolvedProvider",
    *,
    max_tokens: int,
    tools: list[dict] | None = None,
    stream_usage: bool = False,
    max_retries: int = _MAX_RETRIES,
) -> Any:
    """Build a LangChain chat model for ``provider``; bind ``tools`` when given.

    ``stream_usage`` asks OpenAI-compatible providers to include token usage in
    streamed responses (ChatAnthropic already reports it). ``max_retries`` bounds
    the SDK's automatic backoff on transient failures (rate limits / 5xx). Raises
    ``ValueError`` for an unsupported protocol so the caller can surface a clear
    error.
    """
    common = dict(
        model=provider.model,
        base_url=provider.base_url,
        api_key=provider.api_key,
        temperature=provider.temperature,
        max_tokens=max_tokens,
        max_retries=max_retries,
    )
    if provider.protocol == ANTHROPIC:
        model: Any = ChatAnthropic(**common)
    elif provider.protocol == OPENAI:
        if stream_usage:
            common["stream_usage"] = True
        model = ChatOpenAI(**common)
    else:
        raise ValueError(f"unsupported protocol '{provider.protocol}'")
    if tools:
        model = model.bind_tools(tools)
    return model


def tool_schemas(specs: list[ToolSpec]) -> list[dict]:
    """Render tool specs into the OpenAI function-schema dicts bind_tools takes."""
    return llm_client.render_tools(OPENAI, specs)


def select_tools(question: str, specs: list[ToolSpec]) -> list[ToolSpec]:
    """Narrow the catalog to the subset relevant to ``question`` (the plan step).

    Scope tools (the user's groups/holdings) are included only when the question
    references the user's own portfolio; everything else is always available.
    """
    q = (question or "").lower()
    if any(kw.lower() in q for kw in _SCOPE_KEYWORDS):
        return list(specs)
    return [s for s in specs if s.name not in _SCOPE_TOOLS]
