"""Analytics DB retention maintenance for daily indicator snapshots (Task 2.4).

Implements openspec ``daily-indicator-snapshots`` Task 2.4 (design D10):

- ``prune_expired(cutoff, budget_s=30)`` deletes rows strictly older than
  ``cutoff`` (``session_date < cutoff``; ``session_date == cutoff`` is retained).
- For every expired date ``T``, the **first** ``BEGIN IMMEDIATE`` delete
  transaction atomically removes ALL ``daily_indicator_settled_covered`` and ALL
  ``daily_indicator_day_stats`` rows for ``T`` BEFORE deleting the first batch
  (<= 500) of ``daily_indicators`` rows, so ``T`` exits both covered and
  fallback latest-date lookup paths immediately—even if the budget expires or
  the process crashes between batches.
- Subsequently deletes in ``<= 500``-key ``BEGIN IMMEDIATE`` batches across all
  five tables (``daily_indicators``, ``daily_indicator_day_stats``,
  ``daily_indicator_run_members``, ``daily_indicator_retry_intents``,
  ``daily_indicator_runs``), re-checking for active running leases on ``T``
  inside EVERY ``BEGIN IMMEDIATE`` transaction and incrementing
  ``analytics_meta.snapshot_revision`` on every committed batch that removes rows.
- All queries use indexed ``SEARCH`` (no full table ``SCAN``) and share the
  single round deadline ``budget_s``. Never runs ``VACUUM``.
"""

from __future__ import annotations

import inspect
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import structlog
from sqlalchemy import delete, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.analytics_db import AnalyticsDatabase
from app.crud.daily_indicator import (
    MAX_ROWS_PER_TX,
    DbBusyError,
    _increment_snapshot_revision_in_tx,
    _make_tx_now,
    _RollbackReturn,
    _run_write_tx,
    _session_scope,
)
from app.models.analytics import (
    DailyIndicator,
    DailyIndicatorDayStats,
    DailyIndicatorRetryIntent,
    DailyIndicatorRun,
    DailyIndicatorRunMember,
    DailyIndicatorSettledCovered,
)
from app.services.indicators_snapshot import VENUES

logger = structlog.get_logger(__name__)

#: Exhaustive venue instrument types for indexed PK lookup on ``settled_covered``.
_ALL_VENUE_TYPES: tuple[str, ...] = tuple(
    sorted({t for spec in VENUES.values() for t in spec.supported_types})
)

#: Exhaustive retry-intent states for indexed lookup on ``ix_retry_intents_state_date``.
_ALL_INTENT_STATES: tuple[str, ...] = (
    "pending",
    "dispatching",
    "claimed",
    "consumed",
    "rejected",
    "retired",
    "abandoned",
    "expired",
)

_PRUNE_BATCH_LIMIT = MAX_ROWS_PER_TX  # 500 keys per transaction
_SKIP_ACTIVE_LEASE = object()


@dataclass(frozen=True)
class PruneResult:
    """Summary of one bounded :func:`prune_expired` maintenance round."""

    cutoff: date
    dates_pruned: tuple[date, ...]
    dates_skipped_active_lease: tuple[date, ...]
    batches_committed: int
    deleted_settled_covered: int
    deleted_day_stats: int
    deleted_indicators: int
    deleted_run_members: int
    deleted_retry_intents: int
    deleted_runs: int
    budget_exhausted: bool


async def _has_active_lease_in_tx(
    sess: AsyncSession,
    session_date: date,
    now_utc: datetime,
) -> bool:
    """Re-verify inside ``BEGIN IMMEDIATE`` whether ``session_date`` has an active lease."""
    row = (
        await sess.execute(
            select(literal_column("1"))
            .select_from(DailyIndicatorRun)
            .where(
                DailyIndicatorRun.session_date == session_date,
                DailyIndicatorRun.status == "running",
                DailyIndicatorRun.lease_until > now_utc,
            )
            .limit(1)
        )
    ).first()
    return row is not None


async def _discover_expired_dates(
    cutoff: date,
    *,
    db: AnalyticsDatabase | None,
    session: AsyncSession | None,
    deadline: float,
    clock: Callable[[], float],
) -> list[date]:
    """Collect distinct ``session_date < cutoff`` across analytics tables via index SEARCH."""
    async with _session_scope(db=db, session=session, deadline=deadline, clock=clock) as sess:
        found: set[date] = set()
        queries = [
            select(DailyIndicator.session_date)
            .distinct()
            .where(DailyIndicator.session_date < cutoff),
            select(DailyIndicatorDayStats.session_date)
            .distinct()
            .where(DailyIndicatorDayStats.session_date < cutoff),
            select(DailyIndicatorRun.session_date)
            .distinct()
            .where(DailyIndicatorRun.session_date < cutoff),
        ]
        # Single-equality probes on leading index columns guarantee B-tree SEARCH
        # (never an IN-list full index SCAN) even after ANALYZE.
        for inst_type in _ALL_VENUE_TYPES:
            queries.append(
                select(DailyIndicatorSettledCovered.session_date)
                .distinct()
                .where(
                    DailyIndicatorSettledCovered.type == inst_type,
                    DailyIndicatorSettledCovered.session_date < cutoff,
                )
            )
        for st in _ALL_INTENT_STATES:
            queries.append(
                select(DailyIndicatorRetryIntent.session_date)
                .distinct()
                .where(
                    DailyIndicatorRetryIntent.state == st,
                    DailyIndicatorRetryIntent.session_date < cutoff,
                )
            )
        for q in queries:
            rows = (await sess.execute(q)).scalars().all()
            found.update(rows)
        return sorted(found)


async def _delete_indicator_keys_in_tx(
    sess: AsyncSession,
    session_date: date,
    keys: list[tuple[str, str]],
) -> int:
    """Delete ``<= 500`` ``daily_indicators`` rows via clustered PK prefix."""
    by_type: dict[str, list[str]] = {}
    for inst_type, code in keys:
        by_type.setdefault(inst_type, []).append(code)
    deleted = 0
    for inst_type, code_list in by_type.items():
        res = await sess.execute(
            delete(DailyIndicator).where(
                DailyIndicator.session_date == session_date,
                DailyIndicator.type == inst_type,
                DailyIndicator.code.in_(code_list),
            )
        )
        deleted += int(res.rowcount or 0)
    return deleted


async def _invoke_hook(
    hook: Callable[[date, str, int], Awaitable[None] | None] | None,
    session_date: date,
    stage: str,
    batch_num: int,
) -> None:
    if hook is None:
        return
    res = hook(session_date, stage, batch_num)
    if inspect.isawaitable(res):
        await res


async def prune_expired(
    cutoff: date,
    budget_s: float = 30.0,
    *,
    now: datetime | Callable[[], datetime] | None = None,
    on_batch_committed: Callable[[date, str, int], Awaitable[None] | None] | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> PruneResult:
    """Prune expired analytics rows (``session_date < cutoff``) in bounded <= 500-key batches.

    For each expired date ``T``:
    1. First ``BEGIN IMMEDIATE`` tx re-checks active leases, deletes ALL
       ``daily_indicator_settled_covered`` and ALL ``daily_indicator_day_stats``
       rows for ``T``, deletes the first ``<= 500`` ``daily_indicators`` rows,
       and increments ``snapshot_revision``.
    2. Subsequent ``BEGIN IMMEDIATE`` txs delete ``<= 500`` keys per tx from
       ``daily_indicators``, ``daily_indicator_day_stats`` (defensive),
       ``daily_indicator_run_members``, ``daily_indicator_retry_intents``, and
       ``daily_indicator_runs``, each re-checking active leases and bumping
       ``snapshot_revision``.
    """
    eff_deadline = deadline if deadline is not None else (clock() + budget_s)
    tx_now = _make_tx_now(now, clock)

    del_settled = 0
    del_day_stats = 0
    del_indicators = 0
    del_members = 0
    del_intents = 0
    del_runs = 0
    batches_committed = 0
    dates_pruned: list[date] = []
    dates_skipped: list[date] = []
    budget_exhausted = False

    if clock() >= eff_deadline:
        return PruneResult(
            cutoff=cutoff,
            dates_pruned=(),
            dates_skipped_active_lease=(),
            batches_committed=0,
            deleted_settled_covered=0,
            deleted_day_stats=0,
            deleted_indicators=0,
            deleted_run_members=0,
            deleted_retry_intents=0,
            deleted_runs=0,
            budget_exhausted=True,
        )

    try:
        expired_dates = await _discover_expired_dates(
            cutoff, db=db, session=session, deadline=eff_deadline, clock=clock
        )
    except DbBusyError:
        return PruneResult(
            cutoff=cutoff,
            dates_pruned=(),
            dates_skipped_active_lease=(),
            batches_committed=0,
            deleted_settled_covered=0,
            deleted_day_stats=0,
            deleted_indicators=0,
            deleted_run_members=0,
            deleted_retry_intents=0,
            deleted_runs=0,
            budget_exhausted=True,
        )

    for target_date in expired_dates:
        if clock() >= eff_deadline:
            budget_exhausted = True
            break

        skipped_this_date = False
        date_had_commit = False

        # --- Tx 1: atomically remove T from settled_covered + day_stats + first 500 indicators ---
        async def _first_batch(sess: AsyncSession, d: date = target_date) -> Any:
            if await _has_active_lease_in_tx(sess, d, tx_now()):
                raise _RollbackReturn(_SKIP_ACTIVE_LEASE)

            ds_types = list(
                (
                    await sess.execute(
                        select(DailyIndicatorDayStats.type).where(
                            DailyIndicatorDayStats.session_date == d
                        )
                    )
                )
                .scalars()
                .all()
            )
            types_to_clear = sorted(set(_ALL_VENUE_TYPES) | set(ds_types))

            sc_res = await sess.execute(
                delete(DailyIndicatorSettledCovered).where(
                    DailyIndicatorSettledCovered.type.in_(types_to_clear),
                    DailyIndicatorSettledCovered.session_date == d,
                )
            )
            ds_res = await sess.execute(
                delete(DailyIndicatorDayStats).where(
                    DailyIndicatorDayStats.session_date == d
                )
            )

            ind_keys = [
                (str(r.type), str(r.code))
                for r in (
                    await sess.execute(
                        select(DailyIndicator.type, DailyIndicator.code)
                        .where(DailyIndicator.session_date == d)
                        .limit(_PRUNE_BATCH_LIMIT)
                    )
                ).all()
            ]
            ind_del = (
                await _delete_indicator_keys_in_tx(sess, d, ind_keys) if ind_keys else 0
            )
            sc_del = int(sc_res.rowcount or 0)
            ds_del = int(ds_res.rowcount or 0)
            if sc_del + ds_del + ind_del > 0:
                await _increment_snapshot_revision_in_tx(sess)
            return (sc_del, ds_del, ind_del, len(ind_keys))

        try:
            first_res = await _run_write_tx(
                _first_batch, db=db, session=session, deadline=eff_deadline, clock=clock
            )
        except DbBusyError:
            budget_exhausted = True
            break

        if first_res is _SKIP_ACTIVE_LEASE:
            dates_skipped.append(target_date)
            continue

        sc_del, ds_del, ind_del, ind_fetched = first_res
        del_settled += sc_del
        del_day_stats += ds_del
        del_indicators += ind_del
        if sc_del + ds_del + ind_del > 0:
            batches_committed += 1
            date_had_commit = True
            await _invoke_hook(on_batch_committed, target_date, "first_batch", batches_committed)

        # --- Remaining daily_indicators batches (<= 500 keys/tx) ---
        while ind_fetched >= _PRUNE_BATCH_LIMIT:
            if clock() >= eff_deadline:
                budget_exhausted = True
                break

            async def _ind_batch(sess: AsyncSession, d: date = target_date) -> Any:
                if await _has_active_lease_in_tx(sess, d, tx_now()):
                    raise _RollbackReturn(_SKIP_ACTIVE_LEASE)
                keys = [
                    (str(r.type), str(r.code))
                    for r in (
                        await sess.execute(
                            select(DailyIndicator.type, DailyIndicator.code)
                            .where(DailyIndicator.session_date == d)
                            .limit(_PRUNE_BATCH_LIMIT)
                        )
                    ).all()
                ]
                if not keys:
                    return (0, 0)
                cnt = await _delete_indicator_keys_in_tx(sess, d, keys)
                if cnt > 0:
                    await _increment_snapshot_revision_in_tx(sess)
                return (cnt, len(keys))

            try:
                ind_res = await _run_write_tx(
                    _ind_batch, db=db, session=session, deadline=eff_deadline, clock=clock
                )
            except DbBusyError:
                budget_exhausted = True
                break
            if ind_res is _SKIP_ACTIVE_LEASE:
                skipped_this_date = True
                break
            cnt, ind_fetched = ind_res
            del_indicators += cnt
            if cnt > 0:
                batches_committed += 1
                date_had_commit = True
                await _invoke_hook(
                    on_batch_committed, target_date, "daily_indicators", batches_committed
                )

        if budget_exhausted:
            break
        if skipped_this_date:
            dates_skipped.append(target_date)
            continue

        # --- daily_indicator_run_members batches (<= 500 keys/tx) ---
        while True:
            if clock() >= eff_deadline:
                budget_exhausted = True
                break

            async def _member_batch(sess: AsyncSession, d: date = target_date) -> Any:
                if await _has_active_lease_in_tx(sess, d, tx_now()):
                    raise _RollbackReturn(_SKIP_ACTIVE_LEASE)
                run_ids = list(
                    (
                        await sess.execute(
                            select(DailyIndicatorRun.run_id).where(
                                DailyIndicatorRun.session_date == d
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                if not run_ids:
                    return (0, 0)
                keys: list[tuple[int, str, str]] = []
                for start in range(0, len(run_ids), _PRUNE_BATCH_LIMIT):
                    remaining_slot = _PRUNE_BATCH_LIMIT - len(keys)
                    if remaining_slot <= 0:
                        break
                    sub_ids = run_ids[start : start + _PRUNE_BATCH_LIMIT]
                    mrows = (
                        await sess.execute(
                            select(
                                DailyIndicatorRunMember.run_id,
                                DailyIndicatorRunMember.type,
                                DailyIndicatorRunMember.code,
                            )
                            .where(DailyIndicatorRunMember.run_id.in_(sub_ids))
                            .limit(remaining_slot)
                        )
                    ).all()
                    keys.extend((int(r.run_id), str(r.type), str(r.code)) for r in mrows)
                if not keys:
                    return (0, 0)
                grouped: dict[tuple[int, str], list[str]] = {}
                for rid, itype, code in keys:
                    grouped.setdefault((rid, itype), []).append(code)
                deleted = 0
                for (rid, itype), code_list in grouped.items():
                    res = await sess.execute(
                        delete(DailyIndicatorRunMember).where(
                            DailyIndicatorRunMember.run_id == rid,
                            DailyIndicatorRunMember.type == itype,
                            DailyIndicatorRunMember.code.in_(code_list),
                        )
                    )
                    deleted += int(res.rowcount or 0)
                if deleted > 0:
                    await _increment_snapshot_revision_in_tx(sess)
                return (deleted, len(keys))

            try:
                m_res = await _run_write_tx(
                    _member_batch, db=db, session=session, deadline=eff_deadline, clock=clock
                )
            except DbBusyError:
                budget_exhausted = True
                break
            if m_res is _SKIP_ACTIVE_LEASE:
                skipped_this_date = True
                break
            cnt, fetched_n = m_res
            del_members += cnt
            if cnt > 0:
                batches_committed += 1
                date_had_commit = True
                await _invoke_hook(
                    on_batch_committed, target_date, "daily_indicator_run_members", batches_committed
                )
            if fetched_n < _PRUNE_BATCH_LIMIT:
                break

        if budget_exhausted:
            break
        if skipped_this_date:
            dates_skipped.append(target_date)
            continue

        # --- daily_indicator_retry_intents batches (<= 500 keys/tx) ---
        while True:
            if clock() >= eff_deadline:
                budget_exhausted = True
                break

            async def _intent_batch(sess: AsyncSession, d: date = target_date) -> Any:
                if await _has_active_lease_in_tx(sess, d, tx_now()):
                    raise _RollbackReturn(_SKIP_ACTIVE_LEASE)
                ids: list[int] = []
                for st in _ALL_INTENT_STATES:
                    rem_slot = _PRUNE_BATCH_LIMIT - len(ids)
                    if rem_slot <= 0:
                        break
                    state_ids = list(
                        (
                            await sess.execute(
                                select(DailyIndicatorRetryIntent.intent_id)
                                .where(
                                    DailyIndicatorRetryIntent.state == st,
                                    DailyIndicatorRetryIntent.session_date == d,
                                )
                                .limit(rem_slot)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    ids.extend(int(i) for i in state_ids)
                if not ids:
                    return (0, 0)
                res = await sess.execute(
                    delete(DailyIndicatorRetryIntent).where(
                        DailyIndicatorRetryIntent.intent_id.in_(ids)
                    )
                )
                cnt = int(res.rowcount or 0)
                if cnt > 0:
                    await _increment_snapshot_revision_in_tx(sess)
                return (cnt, len(ids))

            try:
                i_res = await _run_write_tx(
                    _intent_batch, db=db, session=session, deadline=eff_deadline, clock=clock
                )
            except DbBusyError:
                budget_exhausted = True
                break
            if i_res is _SKIP_ACTIVE_LEASE:
                skipped_this_date = True
                break
            cnt, fetched_n = i_res
            del_intents += cnt
            if cnt > 0:
                batches_committed += 1
                date_had_commit = True
                await _invoke_hook(
                    on_batch_committed,
                    target_date,
                    "daily_indicator_retry_intents",
                    batches_committed,
                )
            if fetched_n < _PRUNE_BATCH_LIMIT:
                break

        if budget_exhausted:
            break
        if skipped_this_date:
            dates_skipped.append(target_date)
            continue

        # --- daily_indicator_runs batches (<= 500 keys/tx, deleted LAST) ---
        while True:
            if clock() >= eff_deadline:
                budget_exhausted = True
                break

            async def _run_batch(sess: AsyncSession, d: date = target_date) -> Any:
                if await _has_active_lease_in_tx(sess, d, tx_now()):
                    raise _RollbackReturn(_SKIP_ACTIVE_LEASE)
                ids = list(
                    (
                        await sess.execute(
                            select(DailyIndicatorRun.run_id)
                            .where(DailyIndicatorRun.session_date == d)
                            .limit(_PRUNE_BATCH_LIMIT)
                        )
                    )
                    .scalars()
                    .all()
                )
                if not ids:
                    return (0, 0)
                res = await sess.execute(
                    delete(DailyIndicatorRun).where(DailyIndicatorRun.run_id.in_(ids))
                )
                cnt = int(res.rowcount or 0)
                if cnt > 0:
                    await _increment_snapshot_revision_in_tx(sess)
                return (cnt, len(ids))

            try:
                r_res = await _run_write_tx(
                    _run_batch, db=db, session=session, deadline=eff_deadline, clock=clock
                )
            except DbBusyError:
                budget_exhausted = True
                break
            if r_res is _SKIP_ACTIVE_LEASE:
                skipped_this_date = True
                break
            cnt, fetched_n = r_res
            del_runs += cnt
            if cnt > 0:
                batches_committed += 1
                date_had_commit = True
                await _invoke_hook(
                    on_batch_committed, target_date, "daily_indicator_runs", batches_committed
                )
            if fetched_n < _PRUNE_BATCH_LIMIT:
                break

        if budget_exhausted:
            break
        if skipped_this_date:
            dates_skipped.append(target_date)
            continue
        if date_had_commit:
            dates_pruned.append(target_date)

    return PruneResult(
        cutoff=cutoff,
        dates_pruned=tuple(dates_pruned),
        dates_skipped_active_lease=tuple(dates_skipped),
        batches_committed=batches_committed,
        deleted_settled_covered=del_settled,
        deleted_day_stats=del_day_stats,
        deleted_indicators=del_indicators,
        deleted_run_members=del_members,
        deleted_retry_intents=del_intents,
        deleted_runs=del_runs,
        budget_exhausted=budget_exhausted,
    )
