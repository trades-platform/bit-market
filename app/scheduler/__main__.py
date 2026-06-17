"""Dedicated scheduler process entry point: ``python -m app.scheduler``.

Runs as a **single** process (unlike the multi-worker web app) so a job fires
exactly once per trigger. It owns one ``AsyncIOScheduler`` and a
:class:`SchedulerManager` that periodically reconciles the live schedule against
the ``scheduled_jobs`` table. Shut down cleanly on SIGINT/SIGTERM.
"""

from __future__ import annotations

import asyncio
import signal
from pathlib import Path
from zoneinfo import ZoneInfo

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.core.config import get_settings
from app.core.database import init_db
from app.core.logging import init_logging
from app.main import configure_market_data
from app.scheduler.manager import SchedulerManager
from app.scheduler.prewarm import LOOKAHEAD_SECONDS, KlinePrewarmer
from app.services.scheduler.cache import KlineCache
from app.services.scheduler.channels import bootstrap_channels
from app.services.scheduler.jobs import bootstrap_jobs
from app.services.scheduler.runner import JobRuntime

logger = structlog.get_logger(__name__)

TIMEZONE = "Asia/Shanghai"
#: How often the manager re-reads the DB to pick up job edits.
RECONCILE_SECONDS = 60
#: How often the internal pre-warm scans for jobs about to fire.
PREWARM_INTERVAL_SECONDS = 30
#: Cache TTL must outlast the pre-warm lookahead so warmed entries stay fresh
#: until the job actually fires.
KLINE_CACHE_TTL_SECONDS = LOOKAHEAD_SECONDS + 30


async def _run() -> None:
    settings = get_settings()
    init_logging(log_file=settings.scheduler_log_file)
    import app.models  # noqa: F401 - register mappers / create tables

    configure_market_data(settings)
    Path("data").mkdir(exist_ok=True)
    await init_db()

    bootstrap_jobs()
    bootstrap_channels()

    scheduler = AsyncIOScheduler(timezone=ZoneInfo(TIMEZONE))
    kline = KlineCache(ttl_seconds=KLINE_CACHE_TTL_SECONDS)
    runtime = JobRuntime(kline=kline, settings=settings)
    manager = SchedulerManager(scheduler, runtime)
    prewarmer = KlinePrewarmer(kline)

    # Seed the schedule before starting, then keep it in sync on an interval.
    await manager.reconcile()
    scheduler.add_job(
        manager.reconcile,
        trigger="interval",
        seconds=RECONCILE_SECONDS,
        id="__reconcile__",
        max_instances=1,
        coalesce=True,
    )
    # Internal pre-warm: derive upcoming codes from the schedule and bulk-load
    # their klines into the shared cache just before the analysis jobs fire.
    scheduler.add_job(
        prewarmer.run,
        trigger="interval",
        seconds=PREWARM_INTERVAL_SECONDS,
        id="__prewarm__",
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    user_jobs = sum(1 for j in scheduler.get_jobs() if j.id.startswith("job-"))
    logger.info("scheduler.started", jobs=user_jobs, tz=TIMEZONE)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - non-POSIX
            pass

    try:
        await stop.wait()
    finally:
        logger.info("scheduler.stopping")
        scheduler.shutdown(wait=True)
        logger.info("scheduler.stopped")


def main() -> None:
    try:
        asyncio.run(_run())
    except (KeyboardInterrupt, SystemExit):  # pragma: no cover
        pass


if __name__ == "__main__":
    main()
