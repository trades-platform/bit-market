"""Pure, layered momentum strategy core (no DB, no network, no scheduler).

Layers: scorers -> signal (roles, gates) -> hold -> selection -> policy -> paper broker,
driven by :func:`replay` from a strategy's start date. See the OpenSpec change
``add-momentum-strategy-management`` (design D1-D15a).
"""

from app.services.strategy.momentum.bars import Bars, MarketView, PreparedPanel, TodayBars, align, prepare
from app.services.strategy.momentum.cutoff import synthesize_today, validate_cutoff
from app.services.strategy.momentum.errors import (
    ConfigurationError,
    InsufficientHistoryError,
    PolicyError,
    SelectionError,
    StrategyError,
)
from app.services.strategy.momentum.hold import HoldContext, HoldRule, MinHold, NoHold
from app.services.strategy.momentum.jsonable import to_jsonable
from app.services.strategy.momentum.paper import CostModel, Order, PaperBroker, Trade
from app.services.strategy.momentum.policy import (
    EqualWeight,
    PolicyContext,
    PositionPolicy,
    RsrsCashBuffer,
    validate_weights,
)
from app.services.strategy.momentum.presets import PRESET_FAMILY_LABELS, PRESETS, get_preset
from app.services.strategy.momentum.replay import (
    BookState,
    DayState,
    Decision,
    MomentumConfig,
    PoolEntry,
    ReplayResult,
    Timing,
    advance,
    replay,
    validate_selection,
)
from app.services.strategy.momentum.scorers import (
    Scorer,
    get_scorer,
    register_scorer,
    registered_scorers,
    unregister_scorer,
)
from app.services.strategy.momentum.selection import SelectionContext, SelectionRule, TopK, WaveletBreadth, ranked
from app.services.strategy.momentum.signal import (
    GATE_REASONS,
    Blend,
    Component,
    DualMomentum,
    Role,
    RoleFrames,
    Signal,
    SignalFrames,
)
from app.services.strategy.momentum.snapshot import CodeState, code_states

__all__ = [
    "GATE_REASONS",
    "PRESETS",
    "PRESET_FAMILY_LABELS",
    "Bars",
    "Blend",
    "BookState",
    "CodeState",
    "Component",
    "ConfigurationError",
    "CostModel",
    "DayState",
    "Decision",
    "DualMomentum",
    "EqualWeight",
    "HoldContext",
    "HoldRule",
    "InsufficientHistoryError",
    "MarketView",
    "MinHold",
    "MomentumConfig",
    "NoHold",
    "Order",
    "PaperBroker",
    "PolicyContext",
    "PolicyError",
    "PoolEntry",
    "PositionPolicy",
    "PreparedPanel",
    "ReplayResult",
    "Role",
    "RoleFrames",
    "RsrsCashBuffer",
    "Scorer",
    "SelectionContext",
    "SelectionError",
    "SelectionRule",
    "Signal",
    "SignalFrames",
    "StrategyError",
    "Timing",
    "TodayBars",
    "TopK",
    "Trade",
    "WaveletBreadth",
    "advance",
    "align",
    "code_states",
    "get_preset",
    "get_scorer",
    "prepare",
    "ranked",
    "register_scorer",
    "registered_scorers",
    "replay",
    "synthesize_today",
    "to_jsonable",
    "unregister_scorer",
    "validate_cutoff",
    "validate_selection",
    "validate_weights",
]
