"""Errors raised by the momentum strategy core.

All of them are ``ValueError`` subclasses so callers that only care about "the strategy
cannot be evaluated" can catch one type, while tests and the API can still tell a bad
configuration from missing data.
"""

from __future__ import annotations


class StrategyError(ValueError):
    """Base class for every error the core raises on purpose."""


class ConfigurationError(StrategyError):
    """A strategy, role, cost model or preset is configured with invalid values."""


class InsufficientHistoryError(StrategyError):
    """Fewer bars precede the start bar than the configuration's declared history."""


class SelectionError(StrategyError):
    """A selection rule returned members that break the selection contract."""


class PolicyError(StrategyError):
    """A position policy returned a book that breaks the policy contract."""
