"""Shared registry, request context, and helpers for AI insight tools.

Tools are declared once in a protocol-agnostic registry (name, description,
JSON-Schema parameters, async executor). The LLM client renders them into each
provider protocol's format; the agent loop executes them. Every tool is:

- strictly read-only,
- owner-scoped: the caller's own instruments are the named scope, but a tool
  MAY analyze any market code the user explicitly provides (bounded by a
  per-call cap),
- resilient: a code with no available data becomes a per-code error entry
  rather than failing the whole call; :class:`ToolError` is raised only for
  invalid arguments.

Each tool lives in a namespaced module (``market`` / ``indicator`` /
``analysis`` / ``scope``) and self-registers on import via :func:`register`,
mirroring the screener registry. Adding a tool is a new module plus one import
in :mod:`app.services.ai_insight.tools` — no change to the agent loop.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from core_data import Frequency

from app.services.ai_insight.cache import MarketDataCache

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: Frequencies tools accept (mirrors the market-data provider).
SUPPORTED_FREQUENCIES: tuple[str, ...] = tuple(f.value for f in Frequency)
_DEFAULT_FREQUENCY = Frequency.DAILY.value
_INTRADAY_FREQUENCY = Frequency.HOUR_2.value

#: Bounds for the kline tail length.
_MIN_KLINE_BARS = 1
_MAX_KLINE_BARS = 200
_DEFAULT_KLINE_BARS = 30

#: Upper bound on codes per tool call (guards against runaway model requests;
#: non-owned codes are still reported per-code rather than aborting the call).
_MAX_CODES_PER_CALL = 50


class ToolError(Exception):
    """Raised by an executor for invalid arguments (reported back to the model)."""


@dataclass
class ToolContext:
    """Per-request state shared by every tool invocation.

    ``session`` and ``user_id`` are populated for DB-backed tools (persisted
    scan reads and the caller's own groups/holdings); market/indicator tools
    ignore them.
    """

    #: code -> name for the caller's instruments in scope for this request.
    owned: dict[str, str]
    cache: MarketDataCache
    session: "AsyncSession | None" = None
    user_id: int | None = None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    executor: Callable[..., Awaitable[dict[str, Any]]]
    #: Optional ``(ctx, arguments) -> int``: the instruments a call will actually read, charged
    #: against the request's code budget before execution. Default: ``len(arguments["codes"])``.
    #: It must only read the arguments and the context; an exception or anything but a
    #: non-negative ``int`` refuses the call.
    count_codes: Callable[[ToolContext, dict[str, Any]], int] | None = None


#: Process-wide registry of tools, in registration order.
REGISTRY: dict[str, ToolSpec] = {}


def register(spec: ToolSpec) -> ToolSpec:
    """Register a tool spec by name (last registration wins). Returns the spec."""
    REGISTRY[spec.name] = spec
    return spec


def tool_specs() -> list[ToolSpec]:
    """All registered tools, in registration order."""
    return list(REGISTRY.values())


def _resolve_codes(ctx: ToolContext, codes: Any) -> list[str]:
    if not isinstance(codes, list) or not codes:
        raise ToolError("`codes` must be a non-empty list of instrument codes")
    resolved = [str(c) for c in codes]
    if len(resolved) > _MAX_CODES_PER_CALL:
        raise ToolError("too many codes requested for this analysis")
    return resolved


def _resolve_codes_or_owned(ctx: ToolContext, codes: Any) -> list[str]:
    """Resolve explicit ``codes``, or fall back to the caller's own instruments.

    Used by the read-only "list" tools where an empty request means "all my
    instruments" rather than an error.
    """
    if codes in (None, []):
        if not ctx.owned:
            raise ToolError("no instruments in scope")
        return list(ctx.owned)
    return _resolve_codes(ctx, codes)


def _resolve_freq(freq: Any) -> str:
    if freq in (None, ""):
        return _DEFAULT_FREQUENCY
    if freq not in SUPPORTED_FREQUENCIES:
        raise ToolError(
            f"unsupported freq '{freq}'; allowed: {', '.join(SUPPORTED_FREQUENCIES)}"
        )
    return str(freq)


def _require_user(ctx: ToolContext) -> int:
    if ctx.session is None or ctx.user_id is None:
        raise ToolError("this tool is unavailable in the current context")
    return ctx.user_id


_CODES_PARAM = {
    "type": "array",
    "items": {"type": "string"},
    "description": (
        "Instrument codes to analyze. Prefer the caller's own instruments; you "
        "may also pass any market code the user explicitly names in the question."
    ),
}
_FREQ_PARAM = {
    "type": "string",
    "enum": list(SUPPORTED_FREQUENCIES),
    "description": "Bar frequency (default 1d).",
}
