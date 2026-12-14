"""Dedicated scheduler process entry point: ``python -m app.scheduler``.

Runs as a **single** process (unlike the multi-worker web app) so a job fires
exactly once per trigger. It owns one ``AsyncIOScheduler`` and a
:class:`SchedulerManager` that periodically reconciles the live schedule against
the ``scheduled_jobs`` table. Shut down cleanly on SIGINT/SIGTERM.
"""

from __future__ import annotations

import asyncio
import signal
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger

from app.core.analytics_db import dispose_analytics_engine, init_analytics_db
from app.core.config import get_settings
from app.core.database import init_db
from app.core.logging import init_logging
from app.main import configure_market_data
from app.scheduler.analytics_maintenance import (
    PRUNE_INTERVAL_SECONDS,
    PRUNE_STARTUP_DELAY_SECONDS,
    SWEEPER_INTERVAL_SECONDS,
    RetrySweeper,
    run_prune_once,
    startup_maintenance,
)
from app.scheduler.manager import MAX_INSTANCES, MISFIRE_GRACE_SECONDS, SchedulerManager
from app.scheduler.prewarm import LOOKAHEAD_SECONDS, KlinePrewarmer
from app.scheduler.strategies import RECONCILE_SECONDS as STRATEGY_RECONCILE_SECONDS
from app.scheduler.strategies import StrategyManager, StrategyRunner
from app.services.scheduler.cache import KlineCache
from app.services.scheduler.channels import bootstrap_channels
from app.services.scheduler.jobs import bootstrap_jobs
from app.services.scheduler.runner import JobRuntime, ManualOrigin, run_job
from app.services.trend_agent import validate_agent_config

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
    # Analytics DB: alias errors refuse startup; other failures degrade gracefully.
    await init_analytics_db()
    await startup_maintenance()

    bootstrap_jobs()
    bootstrap_channels()
    validate_agent_config()  # a bad agent preset is a startup error, never silently skipped

    scheduler = AsyncIOScheduler(timezone=ZoneInfo(TIMEZONE))
    kline = KlineCache(ttl_seconds=KLINE_CACHE_TTL_SECONDS)
    runtime = JobRuntime(kline=kline, settings=settings)

    def start_chained(child_id: int, depth: int, origin: ManualOrigin | None = None) -> None:
        """Start a dependent ``after_job`` run immediately as a one-shot.

        Uses a ``chain-`` id namespace (distinct from the reconcile-managed
        ``job-`` ids) with a unique token, so a chained run is never cancelled by
        a reconcile cycle and rapid successive triggers never collide.
        """
        scheduler.add_job(
            run_job,
            trigger=DateTrigger(run_date=datetime.now(ZoneInfo(TIMEZONE))),
            args=[child_id, runtime, depth, origin],
            id=f"chain-{child_id}-{uuid4().hex[:8]}",
            name=f"chain-{child_id}",
            max_instances=MAX_INSTANCES,
            misfire_grace_time=MISFIRE_GRACE_SECONDS,
            coalesce=True,
        )

    runtime.start_chained = start_chained
    manager = SchedulerManager(scheduler, runtime)
    prewarmer = KlinePrewarmer(kline)
    retry_sweeper = RetrySweeper(manager)

    # Managed strategies: their own table, runner and reconcile; never in scheduled_jobs.
    strategy_manager = StrategyManager(scheduler, StrategyRunner(settings))
    interrupted = await strategy_manager.startup()
    if interrupted:
        logger.warning("strategy.dispatch_interrupted_by_restart", runs=interrupted)

    # Seed the schedule before starting, then keep it in sync on an interval.
    await manager.reconcile()
    await strategy_manager.reconcile()
    scheduler.add_job(
        manager.reconcile,
        trigger="interval",
        seconds=RECONCILE_SECONDS,
        id="__reconcile__",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        strategy_manager.reconcile,
        trigger="interval",
        seconds=STRATEGY_RECONCILE_SECONDS,
        id="__strategies__",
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
    # Daily indicator analytics maintenance: retry sweeper (every 5 min) and
    # retention prune + WAL/disk/calendar checks (5 min after startup, then every 6h).
    scheduler.add_job(
        retry_sweeper.run_once,
        trigger="interval",
        seconds=SWEEPER_INTERVAL_SECONDS,
        id="__analytics_retry_sweeper__",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_prune_once,
        trigger="interval",
        seconds=PRUNE_INTERVAL_SECONDS,
        next_run_time=datetime.now(ZoneInfo(TIMEZONE))
        + timedelta(seconds=PRUNE_STARTUP_DELAY_SECONDS),
        id="__analytics_prune__",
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
        await dispose_analytics_engine()
        # Reap the scan-jobs process pool (the web app tears down its own via
        # the lifespan; the scheduler is a separate process and must do it here).
        from app.core.parallel import shutdown_pool
        from app.services.trend_agent import shutdown_agent_executor

        shutdown_pool()
        shutdown_agent_executor()
        logger.info("scheduler.stopped")


def main() -> None:
    try:
        asyncio.run(_run())
    except (KeyboardInterrupt, SystemExit):  # pragma: no cover
        pass


if __name__ == "__main__":
    main()
