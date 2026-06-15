"""Domain models shared across the TUI client.

These are deliberately plain dataclasses (not Pydantic) so the non-UI modules
stay dependency-light and trivially testable.
"""

from __future__ import annotations

from dataclasses import dataclass

#: Instrument types the v1 TUI can monitor. Everything else (hk/us stocks,
#: futures) is omitted from watch tables.
SUPPORTED_TYPES = frozenset({"etf", "cn_stock"})


@dataclass(frozen=True)
class Instrument:
    """A holding or group member as returned by the cloud API."""

    id: int
    type: str
    code: str
    name: str


@dataclass(frozen=True)
class Group:
    """A user-defined instrument group."""

    id: int
    type: str
    name: str


@dataclass(frozen=True)
class QuoteSnapshot:
    """A latest-price snapshot for a single symbol."""

    symbol: str
    name: str | None = None
    price: float | None = None
    change: float | None = None
    change_pct: float | None = None
    prev_close: float | None = None
    timestamp: str | None = None
