"""Managed strategies in the scheduler process (design D10, D17).

``StrategyRunner.run`` evaluates one strategy (serialized per strategy by an ``asyncio.Lock``),
commits a ``strategy_runs`` row first — clearing a served run-now stamp in the same
transaction — and only then dispatches an alert through ``dispatch_isolated`` and records the
per-channel outcome. ``StrategyManager`` reconciles the ``strategies`` table every ~60 s:
recurring ``strategy-<id>`` jobs for enabled strategies, one-shot
``strategy-manual-<id>-<token>`` jobs for run-now stamps (enabled or not). It never touches
scheduled jobs.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import structlog
from apscheduler.events import EVENT_JOB_MISSED, EVENT_JOB_SUBMITTED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from sqlalchemy import delete, select, update

from app.core.config import Settings
from app.core.database import async_session
from app.core.rate_limit import RateLimitUnavailable
from app.crud.strategy import FIELDS, book_key, latest_day
from app.models.strategy import Strategy, StrategyDay, StrategyRun
from app.services.scheduler.channels import ChannelContext, dispatch_isolated
from app.services.scheduler.triggers import build_trigger
from app.services.strategy.momentum import StrategyError
from app.services.strategy.presentation import (
    JOB_NAME,
    build_payload,
    build_run_result,
    committed_views,
    latest_view,
    order_count,
    slim_day_view,
)
from app.services.strategy.runtime import (
    MINUTE_REREAD_DELAY,
    MarketData,
    ProviderMarketData,
    StrategySpec,
    book_to_json,
    evaluate,
    market_now,
    resolve_pool,
    stored_book,
    validated_definition,
)

logger = structlog.get_logger(__name__)

MAX_INSTANCES = 1
MISFIRE_GRACE_SECONDS = 120
RECONCILE_SECONDS = 60
_RECURRING = re.compile(r"^strategy-\d+$")
_MANUAL = re.compile(r"^strategy-manual-(\d+)-")
INTERRUPTED = "error: 通知被重启中断"


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def alert_status_of(results: dict[str, str]) -> str:
    if not results:
        return "not_requested"
    ok = sum(1 for v in results.values() if v == "ok")
    if ok == len(results):
        return "sent"
    return "partial" if ok else "failed"


class StrategyRunner:
    """Evaluate a strategy, store the run, then notify."""

    def __init__(
        self,
        settings: Settings,
        *,
        market_data: Callable[[], MarketData] = ProviderMarketData,
        clock: Callable[[], datetime] = market_now,
        sleep: Callable[[float], None] = time.sleep,
        reread_delay: float = MINUTE_REREAD_DELAY,
        session_factory: Callable[[], Any] = async_session,
    ) -> None:
        self.settings = settings
        self._market_data = market_data
        self._clock = clock
        self._sleep = sleep
        self._reread_delay = reread_delay
        self._session_factory = session_factory
        self._locks: dict[int, asyncio.Lock] = {}

    async def _checkpoint_changed(self, db, current: Strategy, ev, stored) -> bool:
        return await _checkpoint_changed_impl(db, current, ev, stored)

    def lock(self, strategy_id: int) -> asyncio.Lock:
        return self._locks.setdefault(strategy_id, asyncio.Lock())

    async def run(self, strategy_id: int, trigger: str) -> int | None:
        """Run once; returns the stored run id (None if the strategy vanished). Never raises."""
        try:
            async with self.lock(strategy_id):
                return await self._run_locked(strategy_id, trigger)
        except Exception as exc:  # noqa: BLE001 - a run must never break the scheduler
            logger.error("strategy.run.crashed", strategy_id=strategy_id, error=str(exc))
            return None

    async def _run_locked(self, strategy_id: int, trigger: str) -> int | None:
        started = _utcnow()
        perf = time.perf_counter()
        async with self._session_factory() as db:
            row = await db.get(Strategy, strategy_id)
            if row is None:
                return None
            if trigger == "schedule" and not row.enabled:
                return None
            served = row.run_requested_at if trigger == "manual" else None
            ev = None
            spec: StrategySpec | None = None
            error: str | None = None
            try:
                # Inside the recorded-error boundary: a definition edited in the database is
                # re-validated here, and an invalid one becomes an error run, not a lost one.
                definition = validated_definition(row)
                spec = StrategySpec.from_definition(row.id, definition)
                channels = list(definition["channels"])
                alert_params = dict(definition["alert_params"])
                alert_enabled, alert_mode = definition["alert_enabled"], definition["alert_mode"]
                members = await resolve_pool(db, spec)
                latest = await latest_day(db, strategy_id)
                stored = stored_book(latest) if latest is not None else None
            except StrategyError as exc:
                error = str(exc)
            except Exception as exc:  # noqa: BLE001 - recorded on the run
                error = f"{type(exc).__name__}: {exc}"
        if error is None:
            try:
                ev = await asyncio.to_thread(
                    evaluate,
                    spec,
                    members,
                    self._market_data(),
                    trigger=trigger,
                    clock=self._clock,
                    sleep=self._sleep,
                    reread_delay=self._reread_delay,
                    stored=stored,
                )
            except RateLimitUnavailable as exc:
                error = f"限流存储不可用: {exc}"
            except StrategyError as exc:
                error = str(exc)
            except Exception as exc:  # noqa: BLE001 - recorded on the run
                error = f"{type(exc).__name__}: {exc}"

        run = StrategyRun(
            strategy_id=strategy_id,
            trigger=trigger,
            served_request_at=served,
            started_at=started,
            status="error" if error else ev.status,
            error=error or (ev.reason if ev is not None else None),
        )
        will_dispatch = False
        payload = None
        day_rows: list[StrategyDay] = []
        if ev is not None:
            run.run_kind = ev.kind if ev.status == "ok" else None
            run.days_committed = 0
        if error is None and ev.status == "ok":
            view = latest_view(ev)
            run.as_of = ev.as_of
            run.signal_basis = view["signal_basis"]
            run.late = ev.late
            run.outcome = view["outcome"]
            run.portfolio_value = view["portfolio_value"]
            run.nav = view["nav"]
            run.cash = view["cash"]
            run.target_cash_weight = view["target_cash_weight"]
            run.actual_cash_weight = view["actual_cash_weight"]
            run.order_count = order_count(ev)
            run.headline = view["headline"]
            if ev.committed:
                views = committed_views(ev, slim_historical=False)
                last_idx = len(views) - 1
                for i, (day, full_view, refs) in enumerate(zip(ev.result.days, views, ev.refs, strict=False)):
                    day_rows.append(
                        StrategyDay(
                            strategy_id=strategy_id,
                            date=day.date.date(),
                            book_key=ev.book_key,
                            synthesized=bool(full_view.get("synthesized", False)),
                            nav=day.nav,
                            portfolio_value=day.portfolio_value,
                            cash=day.cash,
                            state=book_to_json(day.book, members=ev.members, refs=refs) if i == last_idx else {},
                            view=full_view if i == last_idx else slim_day_view(full_view),
                        )
                    )
                run.days_committed = len(day_rows)
                run.committed_through = day_rows[-1].date
            run.result = build_run_result(ev)
            will_dispatch = alert_enabled and bool(channels) and (alert_mode == "every" or run.order_count > 0)
            if will_dispatch:
                payload = {"job_name": JOB_NAME, "job_display_name": spec.name, "strategy_id": strategy_id,
                           **build_payload(ev)}
        elif ev is not None:
            run.result = build_run_result(ev)
            hl = run.result.get("headline") if isinstance(run.result, dict) else None
            run.headline = hl if isinstance(hl, str) else None
        run.alert_status = "dispatching" if will_dispatch else "not_requested"
        run.finished_at = _utcnow()
        run.duration_ms = int((time.perf_counter() - perf) * 1000)

        async with self._session_factory() as db:
            # The transaction's first statement is a write, so SQLite's write lock is held from here
            # to the commit: an edit, a reset or another writer cannot change the definition or the
            # stored days between the checks below and the inserts (it waits, then sees our commit).
            touched = await db.execute(
                update(Strategy).where(Strategy.id == strategy_id).values(last_run_at=run.finished_at)
            )
            if not touched.rowcount:
                await db.rollback()
                return None
            current = (
                await db.execute(select(Strategy).where(Strategy.id == strategy_id).execution_options(populate_existing=True))
            ).scalar_one()
            if day_rows or (ev is not None and ev.reset):
                # One transaction for the days, the run and the stamp (D18): a failure stores no day.
                # The definition or the stored book may have changed while computing (an edit, a
                # reset, another commit): then nothing is stored and the run says so.
                changed = await self._checkpoint_changed(db, current, ev, stored)
                if changed:
                    run.status, run.error = "error", "策略定义或已保存状态在运行期间被修改, 本次未保存"
                    run.days_committed, run.committed_through, run.run_kind = 0, None, "preview"
                    run.alert_status, will_dispatch = "not_requested", False
                    day_rows = []
                elif ev.reset:
                    await db.execute(delete(StrategyDay).where(StrategyDay.strategy_id == strategy_id))
            db.add(run)
            if served is not None:
                await db.execute(
                    update(Strategy)
                    .where(Strategy.id == strategy_id, Strategy.run_requested_at <= served)
                    .values(run_requested_at=None)
                )
            if day_rows:
                await db.flush()
                if stored is not None and not ev.reset:
                    if stored.row_id is not None:
                        await db.execute(
                            update(StrategyDay)
                            .where(StrategyDay.id == stored.row_id)
                            .values(state={}, view=slim_day_view(dict(stored.view)))
                        )
                    await db.execute(
                        update(StrategyDay)
                        .where(StrategyDay.strategy_id == strategy_id, StrategyDay.date < day_rows[0].date)
                        .values(state={})
                    )
                for day_row in day_rows:
                    day_row.run_id = run.id
                    db.add(day_row)
            await db.commit()
            run_id = run.id
        logger.info("strategy.run.stored", strategy_id=strategy_id, run_id=run_id, status=run.status, trigger=trigger)

        if will_dispatch:
            results = await dispatch_isolated(
                channels,
                payload,
                lambda db: ChannelContext(db, self.settings, None, JOB_NAME, spec.name, alert_params),
                self._session_factory,
            )
            async with self._session_factory() as db:
                await db.execute(
                    update(StrategyRun)
                    .where(StrategyRun.id == run_id)
                    .values(alert_status=alert_status_of(results), alert_channels=results)
                )
                await db.commit()

        # Best-effort post-dispatch housekeeping: must never fail the run or stall alert dispatch.
        # WAL size is already bounded by PRAGMA journal_size_limit + wal_autocheckpoint without blocking
        # readers/writers via wal_checkpoint(TRUNCATE).
        try:
            async with self._session_factory() as db:
                await _prune_old_runs(db, strategy_id, keep=self.settings.strategy_runs_keep_per_strategy)
        except Exception as exc:  # noqa: BLE001 - housekeeping must never break a completed run
            logger.warning("strategy.run.prune_failed", strategy_id=strategy_id, run_id=run_id, error=str(exc))
        return run_id


async def _prune_old_runs(db, strategy_id: int, *, keep: int) -> int:
    """Delete excess ``strategy_runs`` for ``strategy_id`` beyond ``keep``, always sparing the
    newest run and the newest manual run with ``served_request_at``."""
    if keep <= 0:
        return 0
    keep_ids = set(
        (
            await db.execute(
                select(StrategyRun.id)
                .where(StrategyRun.strategy_id == strategy_id)
                .order_by(StrategyRun.id.desc())
                .limit(keep)
            )
        ).scalars()
    )
    if not keep_ids:
        return 0
    latest_manual = await db.scalar(
        select(StrategyRun.id)
        .where(
            StrategyRun.strategy_id == strategy_id,
            StrategyRun.trigger == "manual",
            StrategyRun.served_request_at.is_not(None),
        )
        .order_by(StrategyRun.id.desc())
        .limit(1)
    )
    if latest_manual is not None:
        keep_ids.add(latest_manual)
    res = await db.execute(
        delete(StrategyRun).where(
            StrategyRun.strategy_id == strategy_id,
            StrategyRun.id.not_in(keep_ids),
        )
    )
    if res.rowcount:
        await db.commit()
    return int(res.rowcount or 0)


async def _checkpoint_changed_impl(db, current: Strategy, ev, stored) -> bool:
    """Whether the definition or the stored checkpoint differs from what the evaluation resumed from."""
    if book_key(current) != ev.book_key:
        return True
    if ev.reset:
        return False  # all stored days are discarded anyway
    latest = await latest_day(db, current.id)
    if stored is None:
        return latest is not None
    return latest is None or (latest.id, latest.date, latest.book_key) != (stored.row_id, stored.date, stored.key)


def _signature(row: Strategy) -> str:
    """Every definition field: any change (incl. a direct database edit) is re-validated."""
    return json.dumps({name: getattr(row, name) for name in FIELDS}, sort_keys=True, default=str)


def _trigger_signature(definition: dict) -> str:
    """The validated trigger only: the job is rebuilt (its next run recomputed) only when it changes."""
    return json.dumps([definition["trigger_kind"], definition["trigger_params"]], sort_keys=True, default=str)


class StrategyManager:
    """Keeps APScheduler in sync with the ``strategies`` table."""

    def __init__(
        self,
        scheduler: AsyncIOScheduler,
        runner: StrategyRunner,
        session_factory: Callable[[], Any] = async_session,
    ) -> None:
        self._scheduler = scheduler
        self._runner = runner
        self._session_factory = session_factory
        self._signatures: dict[str, str] = {}
        self._trigger_signatures: dict[str, str] = {}
        # Strategies whose manual one-shot was handed to the executor and has not finished yet.
        # A one-shot still waiting in the job store is found there instead, so a one-shot that
        # APScheduler drops (misfire, removal, failed add) is never mistaken for one in flight.
        self._manual_running: set[int] = set()
        scheduler.add_listener(self._on_manual_event, EVENT_JOB_SUBMITTED | EVENT_JOB_MISSED)

    async def startup(self) -> int:
        """Mark runs left mid-dispatch by a restart as failed (never resent). Returns the count."""
        async with self._session_factory() as db:
            result = await db.execute(
                update(StrategyRun)
                .where(StrategyRun.alert_status == "dispatching")
                .values(alert_status="failed", alert_channels={"*": INTERRUPTED})
            )
            await db.commit()
            return int(result.rowcount or 0)

    async def _run_scheduled(self, strategy_id: int) -> None:
        await self._runner.run(strategy_id, "schedule")

    def _on_manual_event(self, event) -> None:  # type: ignore[no-untyped-def]
        """Track a one-shot from submission; APScheduler 3 detects a misfire only afterwards,
        inside the executor, and then never calls the job — so a miss clears it again."""
        match = _MANUAL.match(event.job_id or "")
        if not match:
            return
        strategy_id = int(match.group(1))
        if event.code == EVENT_JOB_SUBMITTED:
            self._manual_running.add(strategy_id)
        else:
            self._manual_running.discard(strategy_id)

    async def _run_manual(self, strategy_id: int) -> None:
        self._manual_running.add(strategy_id)
        try:
            await self._runner.run(strategy_id, "manual")
        finally:
            self._manual_running.discard(strategy_id)

    def _manual_pending(self, strategy_id: int) -> bool:
        if strategy_id in self._manual_running:
            return True
        prefix = f"strategy-manual-{strategy_id}-"
        return any(job.id.startswith(prefix) for job in self._scheduler.get_jobs())

    def _schedule(self, row: Strategy) -> None:
        job_id = f"strategy-{row.id}"
        try:
            # The full save-time validator, not just the trigger builder: a buildable but
            # forbidden trigger (windowed, UTC, outside the cutoff window) is refused too.
            definition = validated_definition(row)
            trigger = build_trigger(definition["trigger_kind"], definition["trigger_params"])
        except Exception as exc:  # noqa: BLE001 - one bad row must not break the reconcile
            logger.error("strategy.reconcile.invalid_definition", strategy_id=row.id, error=str(exc))
            if self._scheduler.get_job(job_id) is not None:
                self._scheduler.remove_job(job_id)
            self._forget(job_id)
            return
        trigger_sig = _trigger_signature(definition)
        name = f"strategy:{row.name}"
        job = self._scheduler.get_job(job_id)
        if job is not None and self._trigger_signatures.get(job_id) == trigger_sig:
            # Only non-trigger fields changed (name, category, ...): keep the job and its next run.
            if job.name != name:
                self._scheduler.modify_job(job_id, name=name)
            self._signatures[job_id] = _signature(row)
            return
        self._scheduler.add_job(
            self._run_scheduled,
            trigger=trigger,
            args=[row.id],
            id=job_id,
            name=name,
            max_instances=MAX_INSTANCES,
            misfire_grace_time=MISFIRE_GRACE_SECONDS,
            coalesce=True,
            replace_existing=True,
        )
        self._signatures[job_id] = _signature(row)
        self._trigger_signatures[job_id] = trigger_sig

    def _forget(self, job_id: str) -> None:
        self._signatures.pop(job_id, None)
        self._trigger_signatures.pop(job_id, None)

    def _fire_manual(self, row: Strategy) -> None:
        try:
            self._scheduler.add_job(
                self._run_manual,
                trigger=DateTrigger(run_date=datetime.now(self._scheduler.timezone)),
                args=[row.id],
                id=f"strategy-manual-{row.id}-{uuid4().hex[:8]}",
                name=f"strategy-run-now:{row.name}",
                max_instances=MAX_INSTANCES,
                misfire_grace_time=MISFIRE_GRACE_SECONDS,
                coalesce=True,
            )
        except Exception as exc:  # noqa: BLE001 - retried by the next reconcile (the stamp stays)
            logger.error("strategy.reconcile.manual_add_failed", strategy_id=row.id, error=str(exc))

    async def reconcile(self) -> None:
        try:
            async with self._session_factory() as db:
                rows = list((await db.execute(select(Strategy))).scalars())
        except Exception as exc:  # noqa: BLE001
            logger.error("strategy.reconcile.load_failed", error=str(exc))
            return
        wanted: set[str] = set()
        for row in rows:
            if row.enabled:
                job_id = f"strategy-{row.id}"
                wanted.add(job_id)
                if self._signatures.get(job_id) != _signature(row) or self._scheduler.get_job(job_id) is None:
                    self._schedule(row)
            if row.run_requested_at is not None and not self._manual_pending(row.id):
                self._fire_manual(row)
        for job in list(self._scheduler.get_jobs()):
            if _RECURRING.match(job.id) and job.id not in wanted:
                self._scheduler.remove_job(job.id)
                self._forget(job.id)
        for stale in (set(self._signatures) | set(self._trigger_signatures)) - wanted:
            self._forget(stale)
