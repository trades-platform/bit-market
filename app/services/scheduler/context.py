"""The execution context explicitly injected into every job function.

Mirrors the ``ToolContext`` style used by the AI insight loop: dependencies are
passed in explicitly rather than reached for, which keeps job functions testable.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import pandas as pd
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings


class KlineAccessor(Protocol):
    """Read-through kline access (backed by the scheduler's process cache).

    ``market`` / ``markets`` route a code to the backend that serves it, named and
    shaped like ``MarketDataProvider.fetch``'s own parameter. ``None`` means the
    default backend, which is right for A-shares and ETFs and wrong for futures
    and overseas listings -- those come back empty, indistinguishably from an
    instrument that simply did not match.
    """

    async def fetch(
        self, code: str, freq: str, bars: int = ..., market: str | None = ...
    ) -> pd.DataFrame | None: ...

    async def fetch_many(
        self,
        codes: list[str],
        freq: str,
        bars: int = ...,
        markets: Mapping[str, str | None] | None = ...,
    ) -> dict[str, pd.DataFrame | None]: ...


@dataclass
class JobContext:
    """State handed to a job function for a single run."""

    db: AsyncSession
    kline: KlineAccessor
    settings: Settings
    #: The :class:`~app.services.scheduler.runner.ManualOrigin` of a run started by ``/run`` (or
    #: chained from one), or :class:`~app.services.scheduler.runner.IntentOrigin` for a retry
    #: intent run, else ``None``. A job that uses a restricted resource checks it there.
    origin: Any = None
    #: The primary-DB ``scheduled_jobs.id`` of the running row, populated by ``runner.run_job``
    #: (``None`` in direct unit-test calls that omit it).
    job_id: int | None = None
