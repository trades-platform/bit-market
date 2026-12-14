"""Internal kline pre-warm: bulk-load *upcoming* jobs' klines before they fire.

This is **not** a user-facing registry job and is invisible to the admin UI. The
scheduler process runs it on a short interval; on each tick it looks a short
horizon ahead, finds every enabled job whose trigger fires within that horizon,
resolves each one's instrument universe the same way the job itself will, groups
the resulting codes by ``frequency``, and bulk-loads each frequency's code set
into the shared kline cache. When those analysis jobs fire moments later they
read from cache instead of each issuing its own fetch.

A job's universe may be a single ``code``, an explicit ``codes`` list or a
``group_id``; see :func:`_bounded_target` for why a ``scope_type`` job is left
alone.

It takes no parameters: the set of ``(code, frequency)`` to warm is derived from
the schedule itself. A row with an invalid trigger, an unresolvable universe or
no bounded target is skipped so pre-warming never disturbs the schedule.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import select

from app.core.database import async_session
from app.models.scheduled_job import ScheduledJob
from app.services.scheduler.cache import KlineCache
from app.services.scheduler.jobs.daily_indicators_scan import JOB_NAME as DAILY_INDICATORS_JOB
from app.services.scheduler.jobs.trend_insight import JOB_NAME as TREND_INSIGHT_JOB
from app.services.scheduler.triggers import DEFAULT_TZ, build_trigger
from app.services.scheduler.universe import resolve_universe

logger = structlog.get_logger(__name__)

#: How far ahead to look for jobs about to fire. Must be < the cache TTL so a
#: warmed entry is still fresh when the job fires.
LOOKAHEAD_SECONDS = 35
#: Bars to bulk-load per ``(code, frequency)`` (generous so most indicators fit).
PREWARM_BARS = 300
#: Jobs left to their own fetch. ``trend_insight_brief`` reads ``required_bars + 40`` (363 for
#: ``d1_default``) -- deeper than ``PREWARM_BARS``, so a warmed entry never satisfies it and the job
#: would fetch twice -- and enforces its 100-instrument ceiling only after resolving the universe,
#: so warming an oversized group would spend the shared budget on a run that then refuses to
#: analyse. ``daily_indicators_scan`` never uses ``ctx.kline`` or the scheduler disk cache and
#: runs strictly through its own scoped rate-limited transport.
_UNWARMED_JOBS = frozenset({TREND_INSIGHT_JOB, DAILY_INDICATORS_JOB})


def _bounded_target(job: ScheduledJob) -> dict[str, Any] | None:
    """The job's universe as ``resolve_universe`` kwargs, or ``None`` to skip it.

    Only targets an operator sized by hand qualify: a single ``code``, an explicit
    ``codes`` list, or a ``group_id`` — someone chose each member. ``scope_type``
    is deliberately excluded. It means "however many instruments of this type the
    catalogue holds", which grows on its own as instruments are imported, and
    pre-warming it would put the whole type (641 A-shares today) through the
    shared request budget on every tick, starving the live screens that budget
    exists to protect. A job scoped by type is analysed on its own fetches.

    Returning ``None`` for an untargeted row is load-bearing, not tidiness:
    ``resolve_universe`` with no targeting argument resolves to the *entire*
    catalogue by design, so handing it an untargeted row would warm every
    instrument known to the system every ``LOOKAHEAD_SECONDS``.
    """
    if job.job_name in _UNWARMED_JOBS:
        return None
    if job.code:
        return {"code": str(job.code)}
    params = job.params or {}
    codes = params.get("codes")
    if codes:
        return {"codes": codes}
    group_id = params.get("group_id")
    if group_id is not None:
        return {"group_id": group_id}
    return None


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

    async def upcoming(
        self, now: datetime | None = None
    ) -> dict[str, set[tuple[str, str | None]]]:
        """Return ``{frequency: {(code, market)}}`` for jobs firing within the horizon.

        The market rides along because it selects the backend: warming a code
        without it would fetch from somewhere that does not serve it, and the
        job's later read -- routed correctly -- would miss the entry anyway.
        """
        now = now or datetime.now(self._tz)
        horizon = now + self._lookahead

        # Keyed on the pair, not the code: two jobs reading one code the same
        # way warm it once, while two reading it under *different* routings each
        # get their own entry. Keying on the code alone would let the second
        # silently replace the first, leaving one of the jobs unwarmed.
        by_freq: dict[str, set[tuple[str, str | None]]] = defaultdict(set)
        async with async_session() as db:
            rows = (
                await db.execute(
                    select(ScheduledJob).where(ScheduledJob.enabled.is_(True))
                )
            ).scalars().all()

            for job in rows:
                target = _bounded_target(job)
                if target is None:
                    continue
                try:
                    trigger = build_trigger(
                        job.trigger_kind, job.trigger_params or {}, frequency=job.frequency
                    )
                except Exception:  # noqa: BLE001, S112 - a bad row must not block pre-warm
                    continue
                next_fire = trigger.get_next_fire_time(None, now)
                if next_fire is None or next_fire > horizon:
                    continue
                # Resolved only for a job actually about to fire, and with the
                # same function the job will use -- a pre-warm that loaded a
                # different universe than the job reads would pay the fetch and
                # still miss.
                try:
                    universe = await resolve_universe(db, **target)
                except Exception:  # noqa: BLE001 - one bad row must not sink the tick
                    logger.warning("scheduler.prewarm.resolve_failed", job_id=job.id)
                    continue
                by_freq[job.frequency].update((m.code, m.market) for m in universe)
        return {freq: codes for freq, codes in by_freq.items() if codes}

    async def run(self, now: datetime | None = None) -> None:
        """Pre-warm all frequencies whose codes are about to be analyzed."""
        by_freq = await self.upcoming(now)
        warmed = 0
        total = 0
        for freq, pairs in by_freq.items():
            # One warm per routing: a `markets` mapping is keyed by code, so a
            # code appearing under two markets cannot ride in one call. The
            # backend cost is the same either way -- the provider already splits
            # a batch by market before issuing requests.
            by_market: dict[str | None, list[str]] = defaultdict(list)
            for code, market in pairs:
                by_market[market].append(code)
            for market, codes in by_market.items():
                total += len(codes)
                try:
                    warmed += await self._kline.warm(
                        sorted(codes), freq, self._bars, dict.fromkeys(codes, market)
                    )
                except Exception as exc:  # noqa: BLE001 - isolate per-market failures
                    logger.error(
                        "scheduler.prewarm.failed",
                        frequency=freq,
                        market=market,
                        count=len(codes),
                        error=str(exc),
                    )
        # Info, and whenever a warm was attempted. This ran at debug while the
        # default level is INFO, so it never printed -- and since the pre-warmer
        # writes no `job_runs` row either, a tick that warmed nothing looked
        # exactly like one that warmed everything. That is how it went unnoticed
        # that it had stopped matching any job at all.
        #
        # Gated on `by_freq`, not on `warmed`: a warm that resolved codes and got
        # nothing back is the most newsworthy outcome there is (it is what a
        # futures universe does today), and gating on success would hide exactly
        # that. `by_freq` is already empty when nothing resolved, which is the
        # case that genuinely has no news. Reporting `codes` beside `warmed`
        # makes the shortfall readable without a second line.
        if by_freq:
            logger.info(
                "scheduler.prewarm.done",
                frequencies=len(by_freq),
                codes=total,
                warmed=warmed,
            )
