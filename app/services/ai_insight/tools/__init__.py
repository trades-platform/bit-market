"""Read-only, owner-scoped analysis tools for the agentic AI insight loop.

Importing this package registers every built-in tool (mirroring the screener
registry). Tools are grouped by namespace module:

- ``market``    — get_klines, get_quote, analyze_range, get_constituents
- ``indicator`` — compute_indicator (sma / ma_angle / Bollinger %B)
- ``analysis``  — get_quant_score, list_trend_states, list_ma_proximity_states
- ``scope``     — list_groups, list_holdings
- ``trend``     — get_trend_brief

Adding a tool is a new module here plus one import below; the agent loop and the
LLM client are untouched.
"""

from __future__ import annotations

from app.services.ai_insight.tools.base import (
    REGISTRY,
    SUPPORTED_FREQUENCIES,
    ToolContext,
    ToolError,
    ToolSpec,
    register,
    tool_specs,
)

# Import namespace modules so their tools self-register (order sets catalog
# order); the underscore aliases are unused by design (side-effect imports).
from app.services.ai_insight.tools import analysis as _analysis  # noqa: E402,F401
from app.services.ai_insight.tools import market as _market  # noqa: E402,F401
from app.services.ai_insight.tools import indicator as _indicator  # noqa: E402,F401
from app.services.ai_insight.tools import scope as _scope  # noqa: E402,F401
from app.services.ai_insight.tools import trend as _trend  # noqa: F401

# Re-export executors used directly by tests.
from app.services.ai_insight.tools.analysis import (  # noqa: E402
    _get_quant_score,
    _list_ma_proximity_states,
    _list_trend_states,
)
from app.services.ai_insight.tools.indicator import _compute_indicator  # noqa: E402
from app.services.ai_insight.tools.market import (  # noqa: E402
    _analyze_range,
    _get_constituents,
    _get_klines,
    _get_quote,
)
from app.services.ai_insight.tools.scope import _list_groups, _list_holdings  # noqa: E402
from app.services.ai_insight.tools.trend import _get_trend_brief

__all__ = [
    "REGISTRY",
    "SUPPORTED_FREQUENCIES",
    "ToolContext",
    "ToolError",
    "ToolSpec",
    "register",
    "tool_specs",
    "_get_quant_score",
    "_compute_indicator",
    "_get_klines",
    "_get_quote",
    "_analyze_range",
    "_get_constituents",
    "_list_trend_states",
    "_list_ma_proximity_states",
    "_list_groups",
    "_list_holdings",
    "_get_trend_brief",
]
