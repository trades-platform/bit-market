"""Protocol-aware connectivity checks for configured LLM providers.

Supports two API wire protocols:
- ``openai``: OpenAI-compatible ``POST {base_url}/chat/completions``
- ``anthropic``: Claude-compatible ``POST {base_url}/messages``

The check issues a minimal (1-token) completion to validate that the base URL,
credentials, and model name all work together. It never raises on a provider or
network failure; it returns a structured result so callers can surface a message.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, AsyncIterator, Literal

import httpx
import structlog

if TYPE_CHECKING:
    from app.crud.llm_provider import ResolvedProvider
    from app.services.ai_insight.tools import ToolSpec

logger = structlog.get_logger("llm")

OPENAI = "openai"
ANTHROPIC = "anthropic"
SUPPORTED_PROTOCOLS = (OPENAI, ANTHROPIC)

_TIMEOUT = 15.0
#: Timeout for the (non-streaming) tool-support probe.
_PROBE_TIMEOUT = 20.0
#: Timeout for a (non-streaming) tool-calling round.
_CHAT_TIMEOUT = 60.0
#: Timeout for the streaming final answer.
_STREAM_TIMEOUT = httpx.Timeout(120.0, connect=10.0)
#: Token ceiling for model replies in the agentic loop.
_MAX_TOKENS = 2048


#: Tool-calling support as observed by the probe. ``unknown`` never blocks a
#: provider from being saved; it just means the probe was inconclusive.
ToolSupport = Literal["yes", "no", "unknown"]


@dataclass(frozen=True)
class ConnectivityResult:
    ok: bool
    status: int | None
    message: str
    #: Whether the model can call tools. ``unknown`` when the probe could not
    #: run or was inconclusive; it does not affect ``ok``.
    tool_support: ToolSupport = "unknown"


def _build_request(
    protocol: str, base_url: str, api_key: str, model: str
) -> tuple[str, dict[str, str], dict]:
    root = base_url.rstrip("/")
    if protocol == ANTHROPIC:
        url = f"{root}/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}],
        }
    else:  # default to OpenAI-compatible
        url = f"{root}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "content-type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}],
        }
    return url, headers, payload


async def test_connection(
    *, protocol: str, base_url: str, api_key: str, model: str
) -> ConnectivityResult:
    if protocol not in SUPPORTED_PROTOCOLS:
        return ConnectivityResult(False, None, f"Unsupported protocol '{protocol}'")

    url, headers, payload = _build_request(protocol, base_url, api_key, model)
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as http:
            resp = await http.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        return ConnectivityResult(False, None, f"连接失败: {exc}")

    if resp.is_success:
        # Provider is reachable; now probe whether the model can call tools.
        # A probe hiccup must never flip ``ok`` — it maps to ``unknown``.
        tool_support = await _probe_tool_support(protocol, base_url, api_key, model)
        return ConnectivityResult(True, resp.status_code, "连接成功", tool_support)

    # Surface a concise reason from the provider error body when available.
    detail = ""
    try:
        body = resp.json()
        detail = (body.get("error", {}) or {}).get("message") or body.get("message") or ""
    except (ValueError, AttributeError):
        detail = resp.text[:200]
    message = f"HTTP {resp.status_code}"
    if detail:
        message += f": {detail}"
    return ConnectivityResult(False, resp.status_code, message)


def _build_probe_request(
    protocol: str, base_url: str, api_key: str, model: str
) -> tuple[str, dict[str, str], dict]:
    """Build a minimal request that offers one trivial tool to the model.

    The prompt asks the model to invoke a no-op tool; a well-formed tool call in
    the response means the model supports tool calling for this protocol.
    """
    root = base_url.rstrip("/")
    prompt = "Call the noop tool now to acknowledge."
    if protocol == ANTHROPIC:
        url = f"{root}/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": prompt}],
            "tools": [
                {
                    "name": "noop",
                    "description": "A no-op acknowledgement tool. Call it with no arguments.",
                    "input_schema": {"type": "object", "properties": {}},
                }
            ],
        }
    else:  # OpenAI-compatible
        url = f"{root}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "content-type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": prompt}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "noop",
                        "description": "A no-op acknowledgement tool. Call it with no arguments.",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
            "tool_choice": "auto",
        }
    return url, headers, payload


def _response_has_tool_call(protocol: str, data: dict) -> bool:
    if protocol == ANTHROPIC:
        return any(
            isinstance(block, dict) and block.get("type") == "tool_use"
            for block in (data.get("content") or [])
        )
    message = (data.get("choices") or [{}])[0].get("message") or {}
    return bool(message.get("tool_calls"))


async def _probe_tool_support(
    protocol: str, base_url: str, api_key: str, model: str
) -> ToolSupport:
    """Probe whether the model supports tool calling. Never raises.

    Returns ``yes`` on a well-formed tool call, ``no`` when the request succeeds
    without one (or the provider rejects the ``tools`` argument), and ``unknown``
    when the probe itself errors or times out.
    """
    url, headers, payload = _build_probe_request(protocol, base_url, api_key, model)
    try:
        async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT) as http:
            resp = await http.post(url, headers=headers, json=payload)
    except httpx.HTTPError:
        return "unknown"
    if not resp.is_success:
        # Reachability already passed with the same credentials, so a client
        # error here (e.g. 400/422) means the provider rejected the ``tools``
        # argument — i.e. no tool support. A rate limit or server error is
        # transient and inconclusive, so it stays ``unknown``.
        if resp.status_code == 429 or resp.status_code >= 500:
            return "unknown"
        return "no"
    try:
        data = resp.json()
    except ValueError:
        return "unknown"
    return "yes" if _response_has_tool_call(protocol, data) else "no"


# --- Agentic tool calling + streaming ------------------------------------


class LlmError(Exception):
    """Raised on an upstream provider/network error during chat or streaming."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ChatResult:
    """Outcome of one non-streaming model round: tool calls and/or text."""

    text: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, int] | None = None


def render_tools(protocol: str, specs: list["ToolSpec"]) -> list[dict]:
    """Render the unified tool registry into a protocol's wire format."""
    if protocol == ANTHROPIC:
        return [
            {"name": s.name, "description": s.description, "input_schema": s.parameters}
            for s in specs
        ]
    return [
        {
            "type": "function",
            "function": {
                "name": s.name,
                "description": s.description,
                "parameters": s.parameters,
            },
        }
        for s in specs
    ]


def _safe_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _to_openai_messages(turns: list[dict]) -> list[dict]:
    msgs: list[dict] = []
    for turn in turns:
        role = turn["role"]
        if role in ("system", "user", "assistant"):
            msgs.append({"role": role, "content": turn["content"]})
        elif role == "assistant_tool_calls":
            msgs.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments),
                            },
                        }
                        for tc in turn["tool_calls"]
                    ],
                }
            )
        elif role == "tool_results":
            for res in turn["results"]:
                msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": res["id"],
                        "content": res["content"],
                    }
                )
    return msgs


def _to_anthropic(turns: list[dict]) -> tuple[str, list[dict]]:
    system_parts: list[str] = []
    msgs: list[dict] = []
    for turn in turns:
        role = turn["role"]
        if role == "system":
            system_parts.append(turn["content"])
        elif role in ("user", "assistant"):
            msgs.append({"role": role, "content": turn["content"]})
        elif role == "assistant_tool_calls":
            msgs.append(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": tc.id,
                            "name": tc.name,
                            "input": tc.arguments,
                        }
                        for tc in turn["tool_calls"]
                    ],
                }
            )
        elif role == "tool_results":
            msgs.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": res["id"],
                            "content": res["content"],
                        }
                        for res in turn["results"]
                    ],
                }
            )
    return "\n".join(system_parts), msgs


def _chat_request(
    provider: "ResolvedProvider",
    turns: list[dict],
    tools: list["ToolSpec"] | None,
    *,
    stream: bool,
    max_tokens: int = _MAX_TOKENS,
) -> tuple[str, dict[str, str], dict]:
    root = provider.base_url.rstrip("/")
    if provider.protocol == ANTHROPIC:
        url = f"{root}/messages"
        headers = {
            "x-api-key": provider.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        system, msgs = _to_anthropic(turns)
        payload: dict[str, Any] = {
            "model": provider.model,
            "max_tokens": max_tokens,
            "temperature": provider.temperature,
            "messages": msgs,
        }
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = render_tools(ANTHROPIC, tools)
        if stream:
            payload["stream"] = True
    else:
        url = f"{root}/chat/completions"
        headers = {
            "Authorization": f"Bearer {provider.api_key}",
            "content-type": "application/json",
        }
        payload = {
            "model": provider.model,
            "temperature": provider.temperature,
            "max_tokens": max_tokens,
            "messages": _to_openai_messages(turns),
        }
        if tools:
            payload["tools"] = render_tools(OPENAI, tools)
            payload["tool_choice"] = "auto"
        if stream:
            payload["stream"] = True
            # Ask OpenAI-compatible providers to emit a final usage chunk.
            payload["stream_options"] = {"include_usage": True}
    return url, headers, payload


def _parse_chat(protocol: str, data: dict) -> ChatResult:
    if protocol == ANTHROPIC:
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        for block in data.get("content") or []:
            if block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                tool_calls.append(
                    ToolCall(
                        id=block["id"],
                        name=block["name"],
                        arguments=block.get("input") or {},
                    )
                )
        return ChatResult(text="".join(text_parts) or None, tool_calls=tool_calls)

    message = (data.get("choices") or [{}])[0].get("message", {})
    tool_calls = [
        ToolCall(
            id=tc.get("id", ""),
            name=tc.get("function", {}).get("name", ""),
            arguments=_safe_json(tc.get("function", {}).get("arguments")),
        )
        for tc in (message.get("tool_calls") or [])
    ]
    return ChatResult(text=message.get("content"), tool_calls=tool_calls)


async def chat(
    provider: "ResolvedProvider",
    turns: list[dict],
    tools: list["ToolSpec"] | None = None,
    *,
    max_tokens: int = _MAX_TOKENS,
) -> ChatResult:
    """One non-streaming round: returns the model's tool calls and/or text."""
    url, headers, payload = _chat_request(
        provider, turns, tools, stream=False, max_tokens=max_tokens
    )
    try:
        async with httpx.AsyncClient(timeout=_CHAT_TIMEOUT) as http:
            resp = await http.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise LlmError(f"连接失败: {exc}") from exc
    if not resp.is_success:
        raise LlmError(_error_message(resp))
    data = resp.json()
    usage = _log_usage(provider, "tool_round", data.get("usage"))
    result = _parse_chat(provider.protocol, data)
    return replace(result, usage=usage)


async def stream_chat(
    provider: "ResolvedProvider",
    turns: list[dict],
    usage_sink: dict[str, int] | None = None,
    *,
    max_tokens: int = _MAX_TOKENS,
) -> AsyncIterator[str]:
    """Stream the model's final answer as text deltas (no tools).

    When ``usage_sink`` is given, it is populated with the answer's normalized
    token usage once the stream ends.
    """
    url, headers, payload = _chat_request(
        provider, turns, None, stream=True, max_tokens=max_tokens
    )
    is_anthropic = provider.protocol == ANTHROPIC
    usage: dict[str, Any] = {}
    try:
        async with httpx.AsyncClient(timeout=_STREAM_TIMEOUT) as http:
            async with http.stream("POST", url, headers=headers, json=payload) as resp:
                if not resp.is_success:
                    body = await resp.aread()
                    raise LlmError(f"HTTP {resp.status_code}: {body[:200].decode(errors='replace')}")
                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    _accumulate_usage(is_anthropic, chunk, usage)
                    text = _stream_delta(is_anthropic, chunk)
                    if text:
                        yield text
    except httpx.HTTPError as exc:
        raise LlmError(f"连接中断: {exc}") from exc
    finally:
        normalized = _log_usage(provider, "answer", usage)
        if usage_sink is not None and normalized:
            usage_sink.update(normalized)


def _stream_delta(is_anthropic: bool, chunk: dict) -> str | None:
    if is_anthropic:
        if chunk.get("type") == "content_block_delta":
            return (chunk.get("delta") or {}).get("text")
        return None
    delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
    return delta.get("content")


def _accumulate_usage(is_anthropic: bool, chunk: dict, usage: dict[str, Any]) -> None:
    """Collect token usage from a streaming chunk into ``usage`` in place."""
    if is_anthropic:
        if chunk.get("type") == "message_start":
            start = (chunk.get("message") or {}).get("usage")
            if isinstance(start, dict):
                usage.update(start)
        elif chunk.get("type") == "message_delta":
            delta = chunk.get("usage")
            if isinstance(delta, dict):
                usage.update(delta)
    else:
        # OpenAI-compatible: a trailing chunk carries the full usage object.
        info = chunk.get("usage")
        if isinstance(info, dict):
            usage.update(info)


def _log_usage(provider: "ResolvedProvider", phase: str, usage: dict | None) -> dict[str, int] | None:
    """Normalize, log, and return token usage for one provider call; never raises."""
    normalized = _normalize_usage(usage)
    if normalized is None:
        return None
    logger.info(
        "llm_usage",
        provider=provider.name,
        model=provider.model,
        phase=phase,
        prompt_tokens=normalized["prompt_tokens"],
        completion_tokens=normalized["completion_tokens"],
        total_tokens=normalized["total_tokens"],
    )
    return normalized


def _normalize_usage(usage: dict | None) -> dict[str, int] | None:
    """Map OpenAI/Anthropic usage shapes to prompt/completion/total ints."""
    if not usage:
        return None
    prompt = usage.get("prompt_tokens")
    if prompt is None:
        prompt = usage.get("input_tokens")
    completion = usage.get("completion_tokens")
    if completion is None:
        completion = usage.get("output_tokens")
    prompt = int(prompt or 0)
    completion = int(completion or 0)
    total = usage.get("total_tokens")
    total = int(total) if total is not None else prompt + completion
    if prompt == 0 and completion == 0 and total == 0:
        return None
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total}


def _error_message(resp: httpx.Response) -> str:
    detail = ""
    try:
        body = resp.json()
        detail = (body.get("error", {}) or {}).get("message") or body.get("message") or ""
    except (ValueError, AttributeError):
        detail = resp.text[:200]
    message = f"HTTP {resp.status_code}"
    if detail:
        message += f": {detail}"
    return message
