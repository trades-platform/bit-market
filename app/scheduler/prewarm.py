"""Internal kline pre-warm: bulk-load *upcoming* jobs' klines before they fire.

This is **not** a user-facing registry job and is invisible to the admin UI. The
scheduler process runs it on a short interval; on each tick it looks a short
horizon ahead, finds every enabled, coded job whose trigger fires within that
horizon, groups their codes by ``frequency``, and bulk-loads each frequency's
code set into the shared kline cache. When those analysis jobs fire moments later
they read from cache instead of each issuing its own fetch.

It takes no parameters: the set of ``(code, frequency)`` to warm is derived from
the schedule itself. A row with an invalid trigger or a warm that fails is logged
and skipped so pre-warming never disturbs the schedule.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import select

from app.core.database import async_session
from app.models.scheduled_job import ScheduledJob
from app.services.scheduler.cache import KlineCache
from app.services.scheduler.triggers import DEFAULT_TZ, build_trigger

logger = structlog.get_logger(__name__)

#: How far ahead to look for jobs about to fire. Must be < the cache TTL so a
#: warmed entry is still fresh when the job fires.
LOOKAHEAD_SECONDS = 35
#: Bars to bulk-load per ``(code, frequency)`` (generous so most indicators fit).
PREWARM_BARS = 300


class KlinePrewarmer:
    """Warms the kline cache for jobs about to fire within a short horizon."""

    def __init__(
        self,
        kline: KlineCache,
        *,
        lookahead_seconds: int = LOOKAHEAD_SECONDS,
        bars: int = PREWARM_BARS,
        tz: str = DEFAULT_TZ,
    ) -> None:
        self._kline = kline
        self._lookahead = timedelta(seconds=lookahead_seconds)
        self._bars = bars
        self._tz = ZoneInfo(tz)

    async def upcoming(self, now: datetime | None = None) -> dict[str, set[str]]:
        """Return ``{frequency: {codes}}`` for coded jobs firing within the horizon."""
        now = now or datetime.now(self._tz)
        horizon = now + self._lookahead

        async with async_session() as db:
            rows = (
                await db.execute(
                    select(ScheduledJob).where(
                        ScheduledJob.enabled.is_(True),
                        ScheduledJob.code.is_not(None),
                    )
                )
            ).scalars().all()

        by_freq: dict[str, set[str]] = defaultdict(set)
        for job in rows:
            if job.code is None:
                continue
            try:
                trigger = build_trigger(
                    job.trigger_kind, job.trigger_params or {}, frequency=job.frequency
                )
            except Exception:  # noqa: BLE001 - a bad row must not block pre-warm
                continue
            next_fire = trigger.get_next_fire_time(None, now)
            if next_fire is not None and next_fire <= horizon:
                by_freq[job.frequency].add(job.code)
        return dict(by_freq)

    async def run(self, now: datetime | None = None) -> None:
        """Pre-warm all frequencies whose codes are about to be analyzed."""
        by_freq = await self.upcoming(now)
        warmed = 0
        for freq, codes in by_freq.items():
            try:
                warmed += await self._kline.warm(sorted(codes), freq, self._bars)
            except Exception as exc:  # noqa: BLE001 - isolate per-frequency failures
                logger.error(
                    "scheduler.prewarm.failed",
                    frequency=freq,
                    count=len(codes),
                    error=str(exc),
                )
        if by_freq:
            logger.debug(
                "scheduler.prewarm.done", frequencies=len(by_freq), warmed=warmed
            )
