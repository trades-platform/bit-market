"""Instrument screening service.

Public surface:
- :class:`MarketDataProvider` — fetch daily OHLCV for a batch of plain codes.
- :class:`Screener`, :class:`ScreenHit`, :class:`ScreenerRegistry`, ``registry``.
- :class:`ScreeningService` — orchestrates groups -> codes -> data -> results.
"""

from app.services.screening.provider import MarketDataProvider
from app.services.screening.registry import (
    ScreenerRegistry,
    registry,
)
from app.services.screening.screener import ScreenHit, Screener
from app.services.screening.service import (
    ScreeningService,
    ScreenResult,
)

# Import built-in screeners so they self-register.
from app.services.screening import screeners as _screeners  # noqa: F401,E402

__all__ = [
    "MarketDataProvider",
    "Screener",
    "ScreenHit",
    "ScreenerRegistry",
    "ScreeningService",
    "ScreenResult",
    "registry",
]
