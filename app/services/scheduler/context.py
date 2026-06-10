"""The execution context explicitly injected into every job function.

Mirrors the ``ToolContext`` style used by the AI insight loop: dependencies are
passed in explicitly rather than reached for, which keeps job functions testable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import pandas as pd
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings


class KlineAccessor(Protocol):
    """Read-through kline access (backed by the scheduler's process cache)."""

    async def fetch(self, code: str, freq: str, bars: int = ...) -> pd.DataFrame | None: ...

    async def fetch_many(
        self, codes: list[str], freq: str, bars: int = ...
    ) -> dict[str, pd.DataFrame | None]: ...


@dataclass
class JobContext:
    """State handed to a job function for a single run."""

    db: AsyncSession
    kline: KlineAccessor
    settings: Settings
