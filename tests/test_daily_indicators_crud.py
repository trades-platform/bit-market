"""Comprehensive tests for Task 2.2 analytics CRUD write, lock, roster, finality
upsert, terminal priority, settled_covered, retry-intent lifecycle, and shared
deadline/busy-retry wrapper (``app/crud/daily_indicator.py``).
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, func, select, text, update

from app.core.analytics_db import AnalyticsDatabase
from app.crud.daily_indicator import (
    MAX_BIND_PARAMS,
    MAX_ROWS_PER_DATE_TYPE,
    MAX_ROWS_PER_STMT,
    SCAN_LOCK_NAME,
    SWEEPER_LOCK_NAME,
    DateTypeCapExceededError,
    DbBusyError,
    DiskFullError,
    ExpiredSessionError,
    LostLeaseError,
    RosterAnchorCas,
    RosterInconsistentError,
    RosterMember,
    RosterStateChangedError,
    RunDeadlineExceededError,
    acquire_lock,
    acquire_run,
    append_roster_batch,
    begin_roster,
    claim_intent,
    compute_roster_hash,
    consume_intent,
    create_intent,
    discard_building_roster,
    expire_intents,
    expire_stale_runs,
    finish_run,
    heartbeat,
    intent_is_live,
    mark_dispatching,
    publish_roster,
    record_non_session,
    recover_intents,
    refresh_settled_covered,
    reject_dispatched_intent,
    reject_pending_intent,
    release_lock,
    renew_lock,
    retire_pending_intent,
    revert_to_pending,
    sanitize_error,
    upsert_indicators,
    write_terminal_best_effort,
)
from app.models.analytics import (
    AnalyticsLock,
    AnalyticsMeta,
    DailyIndicator,
    DailyIndicatorDayStats,
    DailyIndicatorRetryIntent,
    DailyIndicatorRosterOverride,
    DailyIndicatorRun,
    DailyIndicatorRunMember,
    DailyIndicatorSettledCovered,
)
from app.services.indicators_snapshot import (
    CALC_VERSION,
    FINALITY_PROVISIONAL,
    FINALITY_RECONCILED,
    FINALITY_VERIFIED,
    ComputedIndicatorRow,
    StoredFinality,
)
from app.services.scheduler.runner import IntentOrigin
from scripts.indicator_roster_override import create_roster_override

CN_TZ = ZoneInfo("Asia/Shanghai")
SESSION_T = date(2026, 12, 14)  # Monday trading day
WINDOW_END_T = datetime(2026, 12, 15, 0, 0, 0, tzinfo=CN_TZ)
CUTOFF_OK = date(2026, 9, 15)


def _sqlite_url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path.as_posix()}"


async def _make_adb(tmp_path: Path, name: str = "analytics.db") -> tuple[AnalyticsDatabase, Path]:
    db_path = tmp_path / name
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await adb.init_analytics_db() is True
    return adb, db_path


async def _get_revision(adb: AnalyticsDatabase) -> int:
    async with adb.analytics_session() as s:
        return int(
            (
                await s.execute(
                    select(AnalyticsMeta.value).where(AnalyticsMeta.key == "snapshot_revision")
                )
            ).scalar_one()
        )


def _make_row(
    code: str = "600000.SH",
    *,
    session_date: date = SESSION_T,
    inst_type: str = "cn_stock",
    last_bar_date: date | None = None,
    is_fresh: bool = True,
    bar_fp: str | None = "aaaaaaaaaaaaaaaa",
    read_at: datetime | None = None,
    bars_count: int = 160,
    gapped: bool = False,
    source: str = "tickflow",
    calc_version: int = CALC_VERSION,
    close: float | None = 10.5,
    amount_20d_med: float | None = 1e8,
    slope20: float | None = 0.12,
    slope26: float | None = 0.15,
    eff25: float | None = 0.45,
    rsrs_z40: float | None = 0.8,
    rsrs_z120: float | None = 1.1,
) -> ComputedIndicatorRow:
    return ComputedIndicatorRow(
        session_date=session_date,
        type=inst_type,
        code=code,
        last_bar_date=last_bar_date or session_date,
        is_fresh=is_fresh,
        bar_fp=bar_fp if is_fresh else None,
        read_at=read_at if is_fresh else None,
        bars_count=bars_count,
        gapped=gapped,
        source=source,
        calc_version=calc_version,
        close=close,
        amount_20d_med=amount_20d_med,
        slope20=slope20,
        slope26=slope26,
        eff25=eff25,
        rsrs_z40=rsrs_z40,
        rsrs_z120=rsrs_z120,
    )


async def _publish_simple_roster(
    adb: AnalyticsDatabase,
    run_id: int,
    run_token: str,
    members: list[RosterMember],
    now: datetime,
    *,
    cutoff: date = CUTOFF_OK,
) -> None:
    rhash = compute_roster_hash(members)
    await begin_roster(run_id, run_token, len(members), rhash, now, cutoff=cutoff, db=adb)
    await append_roster_batch(run_id, run_token, members, now, cutoff=cutoff, db=adb)
    await publish_roster(run_id, run_token, now, cutoff=cutoff, db=adb)


# ---- 1. Ownership, expiry, and settled_covered on takeover ------------------


async def test_acquire_run_ownership_busy_takeover_cutoff_window_and_expiry(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    try:
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)

        # Cutoff and window-closed guards reject before touching DB.
        rev0 = await _get_revision(adb)
        assert (
            await acquire_run(
                date(2026, 9, 14),
                "scope:cn_stock:exchange",
                "cn",
                t0,
                WINDOW_END_T,
                3600,
                cutoff=CUTOFF_OK,
                db=adb,
            )
        ).outcome == "expired_session"
        assert (
            await acquire_run(
                SESSION_T,
                "scope:cn_stock:exchange",
                "cn",
                WINDOW_END_T,
                WINDOW_END_T,
                3600,
                cutoff=CUTOFF_OK,
                db=adb,
            )
        ).outcome == "window_closed"
        assert await _get_revision(adb) == rev0

        # Fresh acquire succeeds and sets 90s lease, deadline, finalize_by (+120s).
        a1 = await acquire_run(
            SESSION_T,
            "scope:cn_stock:exchange",
            "cn",
            t0,
            WINDOW_END_T,
            3600,
            job_id=7,
            job_fingerprint="fp00000000000001",
            cutoff=CUTOFF_OK,
            db=adb,
        )
        assert a1.outcome == "acquired"
        assert a1.run_id is not None and a1.run_token is not None
        assert a1.attempts == 1
        t0_utc = t0.astimezone(UTC).replace(tzinfo=None)
        assert a1.lease_until is not None and a1.run_deadline_at is not None and a1.finalize_by is not None
        assert t0_utc + timedelta(seconds=90) <= a1.lease_until < t0_utc + timedelta(seconds=95)
        assert t0_utc + timedelta(seconds=3600) <= a1.run_deadline_at < t0_utc + timedelta(seconds=3605)
        assert a1.finalize_by == a1.run_deadline_at + timedelta(seconds=120)
        rev1 = await _get_revision(adb)
        assert rev1 == rev0 + 1

        # Concurrent second writer while lease is active -> busy, ledger untouched.
        a_busy = await acquire_run(
            SESSION_T,
            "scope:cn_stock:exchange",
            "cn",
            t0 + timedelta(seconds=30),
            WINDOW_END_T,
            3600,
            cutoff=CUTOFF_OK,
            db=adb,
        )
        assert a_busy.outcome == "busy"
        assert await _get_revision(adb) == rev1

        # Publish ready roster and write 1 provisional fresh + 1 stale row, then let lease expire.
        members = [
            RosterMember("cn_stock", "600000.SH", "SSE"),
            RosterMember("cn_stock", "000001.SZ", "SZSE"),
            RosterMember("cn_stock", "600001.SH", "SSE"),
        ]
        await _publish_simple_roster(adb, a1.run_id, a1.run_token, members, t0)
        await upsert_indicators(
            a1.run_id,
            a1.run_token,
            [
                _make_row("600000.SH", is_fresh=True, read_at=t0),
                _make_row(
                    "000001.SZ",
                    is_fresh=False,
                    last_bar_date=date(2026, 12, 11),
                ),
            ],
            t0,
            cutoff=CUTOFF_OK,
            db=adb,
        )

        # expire_stale_runs BEFORE expiry does nothing; AT/AFTER expiry marks interrupted & counts.
        assert await expire_stale_runs(a1.lease_until - timedelta(seconds=1), cutoff=CUTOFF_OK, db=adb) == []
        expired = await expire_stale_runs(a1.lease_until, cutoff=CUTOFF_OK, db=adb)
        assert expired == [a1.run_id]

        async with adb.analytics_session() as s:
            run_row = await s.get(DailyIndicatorRun, a1.run_id)
            assert run_row is not None
            assert run_row.status == "interrupted"
            assert run_row.expected == 3
            assert run_row.fresh == 1
            assert run_row.stale == 1
            assert run_row.missing == 1
            # Stale row MUST NOT be counted as provisional!
            assert run_row.provisional == 1
            assert run_row.reconciled == 0
            assert run_row.verified == 0

        # Takeover inherits the ready roster, increments attempts, gets a fresh run_token.
        t_take = t0 + timedelta(minutes=12)
        a2 = await acquire_run(
            SESSION_T,
            "scope:cn_stock:exchange",
            "cn",
            t_take,
            WINDOW_END_T,
            3600,
            job_id=7,
            job_fingerprint="fp00000000000001",
            cutoff=CUTOFF_OK,
            db=adb,
        )
        assert a2.outcome == "acquired"
        assert a2.run_id == a1.run_id
        assert a2.run_token != a1.run_token
        assert a2.attempts == 2
        assert a2.roster_state == "ready"
        assert a2.roster_count == 3

        # Old owner's writes are fenced out cleanly.
        with pytest.raises(LostLeaseError):
            await heartbeat(a1.run_id, a1.run_token, t_take, db=adb)
    finally:
        await adb.dispose_analytics_engine()


async def test_acquire_run_full_scope_takeover_refreshes_settled_covered(tmp_path: Path):
    """Taking over a ``complete`` full-scope row (e.g. 18:00 verify run) updates
    ``daily_indicator_settled_covered`` in the same transaction."""
    adb, _ = await _make_adb(tmp_path)
    try:
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)
        t1 = datetime(2026, 12, 14, 15, 55, 0, tzinfo=CN_TZ)
        t_ver = datetime(2026, 12, 14, 18, 0, 0, tzinfo=CN_TZ)

        ex = await acquire_run(
            SESSION_T, "scope:cn_stock:exchange", "cn", t0, WINDOW_END_T, 3600, cutoff=CUTOFF_OK, db=adb
        )
        assert ex.run_id and ex.run_token
        members = [RosterMember("cn_stock", "600000.SH", "SSE")]
        await _publish_simple_roster(adb, ex.run_id, ex.run_token, members, t0)
        await upsert_indicators(
            ex.run_id, ex.run_token, [_make_row("600000.SH", read_at=t0)], t0, cutoff=CUTOFF_OK, db=adb
        )
        # Reconcile at +12m so provisional_rows=0, then finish complete -> settled_covered populated.
        await heartbeat(ex.run_id, ex.run_token, t0 + timedelta(seconds=60), db=adb)
        await upsert_indicators(
            ex.run_id,
            ex.run_token,
            [_make_row("600000.SH", read_at=t1)],
            t0 + timedelta(seconds=70),
            cutoff=CUTOFF_OK,
            db=adb,
        )
        fin = await finish_run(
            ex.run_id, ex.run_token, t0 + timedelta(seconds=75), cutoff=CUTOFF_OK, db=adb
        )
        assert fin.status == "complete"

        async with adb.analytics_session() as s:
            sc = await s.get(DailyIndicatorSettledCovered, ("cn_stock", SESSION_T))
            assert sc is not None and sc.scope_key == "scope:cn_stock:exchange"

        # 18:00 takeover turns exchange row back to 'running' -> settled_covered removed atomically!
        ex2 = await acquire_run(
            SESSION_T, "scope:cn_stock:exchange", "cn", t_ver, WINDOW_END_T, 3600, cutoff=CUTOFF_OK, db=adb
        )
        assert ex2.outcome == "acquired"
        async with adb.analytics_session() as s:
            assert await s.get(DailyIndicatorSettledCovered, ("cn_stock", SESSION_T)) is None
    finally:
        await adb.dispose_analytics_engine()


# ---- 2. Lock fencing & two-phase heartbeat ----------------------------------


async def test_lock_dual_lease_heartbeat_two_phase_and_stale_holder_fencing(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    try:
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)
        a = await acquire_run(
            SESSION_T, "scope:cn_stock:exchange", "cn", t0, WINDOW_END_T, 1800, cutoff=CUTOFF_OK, db=adb
        )
        b = await acquire_run(
            SESSION_T, "scope:cn_stock:catalogue", "cn", t0, WINDOW_END_T, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert a.run_id and a.run_token and b.run_id and b.run_token

        # A acquires the scan lock atomically (dual lease: run lease == lock lease).
        t1 = t0 + timedelta(seconds=20)
        la = await acquire_lock(SCAN_LOCK_NAME, a.run_id, a.run_token, t1, db=adb)
        assert la.acquired is True and la.lease_until is not None
        async with adb.analytics_session() as s:
            run_a = await s.get(DailyIndicatorRun, a.run_id)
            lock_row = await s.get(AnalyticsLock, SCAN_LOCK_NAME)
            assert run_a is not None and lock_row is not None
            assert run_a.lease_until == la.lease_until == lock_row.lease_until

        # B cannot acquire while A holds it; B's pre-lock heartbeat keeps B alive past 90s!
        lb_fail = await acquire_lock(SCAN_LOCK_NAME, b.run_id, b.run_token, t1, db=adb)
        assert lb_fail.acquired is False and lb_fail.lease_until is None

        for step in (30, 60, 90, 120):
            ts = t0 + timedelta(seconds=step)
            ts_utc = ts.astimezone(UTC).replace(tzinfo=None)
            hb_b = await heartbeat(b.run_id, b.run_token, ts, holding_lock=False, db=adb)
            assert ts_utc + timedelta(seconds=90) <= hb_b < ts_utc + timedelta(seconds=95)
            hb_a = await heartbeat(a.run_id, a.run_token, ts, holding_lock=True, db=adb)
            assert ts_utc + timedelta(seconds=90) <= hb_a < ts_utc + timedelta(seconds=95)
            # expire_stale_runs sees NEITHER A nor B as expired!
            assert await expire_stale_runs(ts, cutoff=CUTOFF_OK, db=adb) == []

        # Simulate A's lock stolen/expired before A's post-lock heartbeat -> rollback run lease too!
        t_exp = t0 + timedelta(seconds=215)  # past A's 120+90=210s lease
        hb_b2 = await heartbeat(b.run_id, b.run_token, t0 + timedelta(seconds=150), holding_lock=False, db=adb)
        assert hb_b2 is not None
        lb_ok = await acquire_lock(SCAN_LOCK_NAME, b.run_id, b.run_token, t_exp, db=adb)
        assert lb_ok.acquired is True

        # Stale holder A cannot renew or release B's lock!
        assert await renew_lock(SCAN_LOCK_NAME, a.run_id, a.run_token, t_exp, db=adb) is None
        assert await release_lock(SCAN_LOCK_NAME, a.run_id, a.run_token, t_exp, db=adb) is False
        async with adb.analytics_session() as s:
            lock_row = await s.get(AnalyticsLock, SCAN_LOCK_NAME)
            assert lock_row is not None
            assert lock_row.holder_run_id == b.run_id
            assert lock_row.holder_token == b.run_token

        # Inject valid run lease on A while B owns scan lock: A's holding_lock=True heartbeat
        # MUST fail on lock update and roll back A's run lease extension too!
        t_a_orig = (t_exp + timedelta(seconds=30)).astimezone(UTC).replace(tzinfo=None)
        async with adb.analytics_session() as s:
            await s.execute(
                update(DailyIndicatorRun)
                .where(DailyIndicatorRun.run_id == a.run_id)
                .values(lease_until=t_a_orig)
            )
            await s.commit()
        with pytest.raises(LostLeaseError):
            await heartbeat(a.run_id, a.run_token, t_exp + timedelta(seconds=5), holding_lock=True, db=adb)
        async with adb.analytics_session() as s:
            run_a_after = await s.get(DailyIndicatorRun, a.run_id)
            assert run_a_after is not None and run_a_after.lease_until == t_a_orig

        # B releases cleanly.
        assert await release_lock(SCAN_LOCK_NAME, b.run_id, b.run_token, t_exp + timedelta(seconds=10), db=adb) is True
        async with adb.analytics_session() as s:
            lock_row = await s.get(AnalyticsLock, SCAN_LOCK_NAME)
            assert lock_row is not None and lock_row.holder_token is None

        # Sweeper lock with holder_run_id=None (NULL-safe acquire, renew, release).
        sw1 = await acquire_lock(SWEEPER_LOCK_NAME, None, "sw-tok-1", t0, db=adb)
        assert sw1.acquired is True
        assert (await acquire_lock(SWEEPER_LOCK_NAME, None, "sw-tok-2", t0 + timedelta(seconds=10), db=adb)).acquired is False
        assert await renew_lock(SWEEPER_LOCK_NAME, None, "sw-tok-1", t0 + timedelta(seconds=20), db=adb) is not None
        assert await release_lock(SWEEPER_LOCK_NAME, None, "sw-tok-2", t0 + timedelta(seconds=20), db=adb) is False
        assert await release_lock(SWEEPER_LOCK_NAME, None, "sw-tok-1", t0 + timedelta(seconds=20), db=adb) is True
    finally:
        await adb.dispose_analytics_engine()


# ---- 3. Full retry-intent lifecycle & intent-bearing acquire_run ------------


async def test_intent_lifecycle_busy_retire_claim_consume_recover_and_expire(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    try:
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)
        fp = "1234567890abcdef"
        scope = "code:cn_stock:600000.SH"

        # Seed an unreconciled run with 1 provisional fresh row.
        r0 = await acquire_run(
            SESSION_T, scope, "cn", t0, WINDOW_END_T, 3600, job_id=10, job_fingerprint=fp, cutoff=CUTOFF_OK, db=adb
        )
        assert r0.run_id and r0.run_token
        await _publish_simple_roster(
            adb, r0.run_id, r0.run_token, [RosterMember("cn_stock", "600000.SH", "SSE")], t0
        )
        await upsert_indicators(
            r0.run_id, r0.run_token, [_make_row("600000.SH", read_at=t0)], t0, cutoff=CUTOFF_OK, db=adb
        )
        f0 = await finish_run(r0.run_id, r0.run_token, t0 + timedelta(seconds=10), cutoff=CUTOFF_OK, db=adb)
        assert f0.status == "unreconciled"

        # create_intent is idempotent while open; seq starts at 1.
        i1 = await create_intent(r0.run_id, SESSION_T, scope, "reconcile", 10, fp, t0, db=adb)
        assert i1 is not None and i1.seq == 1
        assert await create_intent(r0.run_id, SESSION_T, scope, "reconcile", 10, fp, t0, db=adb) is None

        # mark_dispatching CAS, intent_is_live, revert_to_pending token fencing.
        tok_a = await mark_dispatching(i1.intent_id, t0 + timedelta(minutes=1), db=adb)
        assert tok_a is not None
        assert await mark_dispatching(i1.intent_id, t0 + timedelta(minutes=1), db=adb) is None
        origin_a = IntentOrigin(i1.intent_id, tok_a, 10, fp, SESSION_T, scope, "reconcile")
        assert await intent_is_live(origin_a, db=adb) is True
        assert await intent_is_live(
            IntentOrigin(i1.intent_id, "wrong-tok", 10, fp, SESSION_T, scope, "reconcile"), db=adb
        ) is False
        assert await revert_to_pending(i1.intent_id, "wrong-tok", db=adb) is False
        assert await revert_to_pending(i1.intent_id, tok_a, db=adb) is True
        assert await intent_is_live(origin_a, db=adb) is False

        # Re-dispatch with token B; simulate live ordinary run holding lease (temporary busy!).
        tok_b = await mark_dispatching(i1.intent_id, t0 + timedelta(minutes=2), db=adb)
        assert tok_b is not None and tok_b != tok_a
        origin_b = IntentOrigin(i1.intent_id, tok_b, 10, fp, SESSION_T, scope, "reconcile")

        live_run = await acquire_run(
            SESSION_T, scope, "cn", t0 + timedelta(minutes=2), WINDOW_END_T, 3600,
            job_id=10, job_fingerprint=fp, cutoff=CUTOFF_OK, db=adb,
        )
        assert live_run.outcome == "acquired" and live_run.run_token
        rev_before_busy = await _get_revision(adb)

        # Intent acquire hits temporary busy -> rolls back (no ledger/count/rev change),
        # reverts to pending (NEVER retired!).
        busy_res = await acquire_run(
            SESSION_T, scope, "cn", t0 + timedelta(minutes=2, seconds=10), WINDOW_END_T, 3600,
            intent=origin_b, cutoff=CUTOFF_OK, db=adb,
        )
        assert busy_res.outcome == "busy"
        assert await _get_revision(adb) == rev_before_busy
        async with adb.analytics_session() as s:
            ir = await s.get(DailyIndicatorRetryIntent, i1.intent_id)
            rr = await s.get(DailyIndicatorRun, r0.run_id)
            assert ir is not None and ir.state == "pending" and ir.dispatch_token is None
            assert rr is not None and rr.reconcile_runs == 0 and rr.attempts == 2

        # Let live_run's lease expire WITHOUT calling expire_stale_runs -> expired 'running'
        # is treated as 'interrupted', so reconcile intent IS eligible!
        t_re = t0 + timedelta(minutes=12)
        tok_c = await mark_dispatching(i1.intent_id, t_re, db=adb)
        assert tok_c is not None
        origin_c = IntentOrigin(i1.intent_id, tok_c, 10, fp, SESSION_T, scope, "reconcile")

        # Stale token B attempting acquire_run -> claim affects 0 rows -> rollback & intent_stale.
        stale_res = await acquire_run(
            SESSION_T, scope, "cn", t_re, WINDOW_END_T, 3600,
            intent=origin_b, cutoff=CUTOFF_OK, db=adb,
        )
        assert stale_res.outcome == "intent_stale"
        async with adb.analytics_session() as s:
            ir = await s.get(DailyIndicatorRetryIntent, i1.intent_id)
            rr = await s.get(DailyIndicatorRun, r0.run_id)
            assert ir is not None and ir.state == "dispatching" and ir.dispatch_token == tok_c
            assert rr is not None and rr.reconcile_runs == 0 and rr.attempts == 2

        # Live token C claims atomically and increments reconcile_runs to 1!
        acq_c = await acquire_run(
            SESSION_T, scope, "cn", t_re, WINDOW_END_T, 3600,
            intent=origin_c, cutoff=CUTOFF_OK, db=adb,
        )
        assert acq_c.outcome == "acquired" and acq_c.run_id == r0.run_id and acq_c.run_token
        async with adb.analytics_session() as s:
            ir = await s.get(DailyIndicatorRetryIntent, i1.intent_id)
            rr = await s.get(DailyIndicatorRun, r0.run_id)
            assert ir is not None and ir.state == "claimed" and ir.claimed_by_run_token == acq_c.run_token
            assert rr is not None and rr.reconcile_runs == 1 and rr.attempts == 3

        # Lost lease on finish_run MUST NOT consume the claimed intent.
        with pytest.raises(LostLeaseError):
            await finish_run(
                r0.run_id, acq_c.run_token, t_re + timedelta(seconds=95),
                intent_id=i1.intent_id, cutoff=CUTOFF_OK, db=adb,
            )
        async with adb.analytics_session() as s:
            ir = await s.get(DailyIndicatorRetryIntent, i1.intent_id)
            assert ir is not None and ir.state == "claimed"

        # recover_intents abandons orphaned claimed intent (count=1 < 3) and regenerates seq=2!
        rec1 = await recover_intents(t_re + timedelta(seconds=95), db=adb)
        assert rec1.abandoned_ids == (i1.intent_id,)
        assert len(rec1.regenerated_ids) == 1
        i2_id = rec1.regenerated_ids[0]
        async with adb.analytics_session() as s:
            i1_row = await s.get(DailyIndicatorRetryIntent, i1.intent_id)
            i2_row = await s.get(DailyIndicatorRetryIntent, i2_id)
            assert i1_row is not None and i1_row.state == "abandoned"
            assert i2_row is not None and i2_row.state == "pending" and i2_row.seq == 2

        # Dispatch i2, let >10 min pass unclaimed -> recover_intents reverts to pending (no count).
        t_d2 = t_re + timedelta(minutes=2)
        tok_d2 = await mark_dispatching(i2_id, t_d2, db=adb)
        assert tok_d2 is not None
        assert (await recover_intents(t_d2 + timedelta(seconds=599), db=adb)).reverted_ids == ()
        rec2 = await recover_intents(t_d2 + timedelta(seconds=601), db=adb)
        assert rec2.reverted_ids == (i2_id,)

        # Re-dispatch i2, reconcile the indicator row to finality=1, finish_run consumes i2!
        t_d2b = t_d2 + timedelta(minutes=11)
        tok_d2b = await mark_dispatching(i2_id, t_d2b, db=adb)
        assert tok_d2b is not None
        acq_d2 = await acquire_run(
            SESSION_T, scope, "cn", t_d2b, WINDOW_END_T, 3600,
            intent=IntentOrigin(i2_id, tok_d2b, 10, fp, SESSION_T, scope, "reconcile"),
            cutoff=CUTOFF_OK, db=adb,
        )
        assert acq_d2.outcome == "acquired" and acq_d2.run_token
        await upsert_indicators(
            r0.run_id, acq_d2.run_token, [_make_row("600000.SH", read_at=t_d2b)],
            t_d2b, cutoff=CUTOFF_OK, db=adb,
        )
        fin_d2 = await finish_run(
            r0.run_id, acq_d2.run_token, t_d2b + timedelta(seconds=5),
            intent_id=i2_id, cutoff=CUTOFF_OK, db=adb,
        )
        assert fin_d2.status == "complete" and fin_d2.intent_consumed is True
        async with adb.analytics_session() as s:
            i2_after = await s.get(DailyIndicatorRetryIntent, i2_id)
            assert i2_after is not None and i2_after.state == "consumed"

        # Now run is 'complete': a new reconcile intent (seq=3) retires with 'not_eligible',
        # and does NOT block future seq=4 regeneration!
        i3 = await create_intent(r0.run_id, SESSION_T, scope, "reconcile", 10, fp, t_d2b, db=adb)
        assert i3 is not None and i3.seq == 3
        tok_3 = await mark_dispatching(i3.intent_id, t_d2b, db=adb)
        assert tok_3 is not None
        ret_3 = await acquire_run(
            SESSION_T, scope, "cn", t_d2b + timedelta(seconds=10), WINDOW_END_T, 3600,
            intent=IntentOrigin(i3.intent_id, tok_3, 10, fp, SESSION_T, scope, "reconcile"),
            cutoff=CUTOFF_OK, db=adb,
        )
        assert ret_3.outcome == "intent_retired" and ret_3.retire_reason == "not_eligible"
        i4 = await create_intent(r0.run_id, SESSION_T, scope, "reconcile", 10, fp, t_d2b, db=adb)
        assert i4 is not None and i4.seq == 4
        assert await retire_pending_intent(i4.intent_id, "not_eligible", db=adb) is True

        # Reject pending & reject dispatched helpers (fenced).
        i5 = await create_intent(r0.run_id, SESSION_T, scope, "reconcile", 10, fp, t_d2b, db=adb)
        assert i5 is not None and i5.seq == 5
        assert await reject_pending_intent(i5.intent_id, "job_changed", db=adb) is True
        i6 = await create_intent(r0.run_id, SESSION_T, scope, "reconcile", 10, fp, t_d2b, db=adb)
        assert i6 is not None and i6.seq == 6
        tok_6 = await mark_dispatching(i6.intent_id, t_d2b, db=adb)
        assert tok_6 is not None
        assert await reject_dispatched_intent(i6.intent_id, "stale-tok", "intent_mismatch", db=adb) is False
        assert await reject_dispatched_intent(i6.intent_id, tok_6, "intent_mismatch", db=adb) is True

        # Direct claim_intent / consume_intent field-matching & busy-beats-cap_reached check:
        # Even when reconcile_runs == 3, a live owner holding the lease MUST return 'busy'
        # and revert to 'pending' (NEVER 'retired')!
        i7 = await create_intent(r0.run_id, SESSION_T, scope, "reconcile", 10, fp, t_d2b, db=adb)
        assert i7 is not None and i7.seq == 7
        tok_7 = await mark_dispatching(i7.intent_id, t_d2b, db=adb)
        assert tok_7 is not None
        async with adb.analytics_session() as s:
            await s.execute(text("BEGIN IMMEDIATE"))
            # Wrong job_fingerprint -> claim_intent returns False!
            assert (
                await claim_intent(
                    s,
                    intent_id=i7.intent_id,
                    dispatch_token=tok_7,
                    run_token="tok-wrong",
                    session_date=SESSION_T,
                    scope_key=scope,
                    kind="reconcile",
                    job_id=10,
                    job_fingerprint="0000000000000000",
                    now=t_d2b,
                )
                is False
            )
            # consume_intent on un-claimed intent returns False!
            assert await consume_intent(s, intent_id=i7.intent_id, run_token="tok-wrong") is False
            await s.rollback()

        t_busy_cap = t_d2b + timedelta(minutes=1)
        holder = await acquire_run(
            SESSION_T, scope, "cn", t_busy_cap, WINDOW_END_T, 3600,
            job_id=10, job_fingerprint=fp, cutoff=CUTOFF_OK, db=adb,
        )
        assert holder.outcome == "acquired"
        async with adb.analytics_session() as s:
            await s.execute(
                update(DailyIndicatorRun)
                .where(DailyIndicatorRun.run_id == r0.run_id)
                .values(reconcile_runs=3)
            )
            await s.commit()
        busy_cap = await acquire_run(
            SESSION_T, scope, "cn", t_busy_cap + timedelta(seconds=5), WINDOW_END_T, 3600,
            intent=IntentOrigin(i7.intent_id, tok_7, 10, fp, SESSION_T, scope, "reconcile"),
            cutoff=CUTOFF_OK, db=adb,
        )
        assert busy_cap.outcome == "busy"
        async with adb.analytics_session() as s:
            i7_after = await s.get(DailyIndicatorRetryIntent, i7.intent_id)
            assert i7_after is not None and i7_after.state == "pending"
    finally:
        await adb.dispose_analytics_engine()


async def test_intent_verify_boundary_failed_scope_cap_window_and_expire(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    try:
        t_fri = date(2026, 12, 11)  # Friday; next trading day is Monday 2026-12-14 00:00 CN
        win_fri = datetime(2026, 12, 14, 0, 0, 0, tzinfo=CN_TZ)
        t_scan = datetime(2026, 12, 11, 15, 43, 0, tzinfo=CN_TZ)
        fp = "fedcba0987654321"
        scope = "code:cn_stock:600000.SH"

        # Seed a FAILED run that persisted a fresh provisional row (eligible for verify at >= 18:00!).
        r = await acquire_run(
            t_fri, scope, "cn", t_scan, win_fri, 3600, job_id=20, job_fingerprint=fp, cutoff=CUTOFF_OK, db=adb
        )
        assert r.run_id and r.run_token
        await _publish_simple_roster(
            adb, r.run_id, r.run_token, [RosterMember("cn_stock", "600000.SH", "SSE")], t_scan
        )
        await upsert_indicators(
            r.run_id,
            r.run_token,
            [_make_row("600000.SH", session_date=t_fri, read_at=t_scan)],
            t_scan,
            cutoff=CUTOFF_OK,
            db=adb,
        )
        fin = await finish_run(
            r.run_id, r.run_token, t_scan + timedelta(seconds=10),
            hard_error_code="db_busy", cutoff=CUTOFF_OK, db=adb,
        )
        assert fin.status == "failed" and fin.provisional == 1

        # Verify intent at 17:59:59 CN (< VERIFY_AT) -> retired / not_eligible.
        v1 = await create_intent(r.run_id, t_fri, scope, "verify", 20, fp, t_scan, db=adb)
        assert v1 is not None
        tv1 = await mark_dispatching(v1.intent_id, datetime(2026, 12, 11, 17, 59, 59, tzinfo=CN_TZ), db=adb)
        assert tv1 is not None
        res_pre = await acquire_run(
            t_fri, scope, "cn", datetime(2026, 12, 11, 17, 59, 59, tzinfo=CN_TZ), win_fri, 3600,
            intent=IntentOrigin(v1.intent_id, tv1, 20, fp, t_fri, scope, "verify"),
            cutoff=CUTOFF_OK, db=adb,
        )
        assert res_pre.outcome == "intent_retired" and res_pre.retire_reason == "not_eligible"

        # Verify intent at exact 18:00:00 CN on FAILED scope with fresh level-0 row -> ACQUIRED!
        v2 = await create_intent(r.run_id, t_fri, scope, "verify", 20, fp, t_scan, db=adb)
        assert v2 is not None and v2.seq == 2
        tv2 = await mark_dispatching(v2.intent_id, datetime(2026, 12, 11, 18, 0, 0, tzinfo=CN_TZ), db=adb)
        assert tv2 is not None
        res_at = await acquire_run(
            t_fri, scope, "cn", datetime(2026, 12, 11, 18, 0, 0, tzinfo=CN_TZ), win_fri, 3600,
            intent=IntentOrigin(v2.intent_id, tv2, 20, fp, t_fri, scope, "verify"),
            cutoff=CUTOFF_OK, db=adb,
        )
        assert res_at.outcome == "acquired" and res_at.run_token
        await finish_run(
            r.run_id, res_at.run_token, datetime(2026, 12, 11, 18, 0, 5, tzinfo=CN_TZ),
            hard_error_code="db_busy", intent_id=v2.intent_id, cutoff=CUTOFF_OK, db=adb,
        )

        # Inject verify_runs=3 -> next verify intent retires with 'cap_reached'.
        async with adb.analytics_session() as s:
            await s.execute(
                update(DailyIndicatorRun)
                .where(DailyIndicatorRun.run_id == r.run_id)
                .values(verify_runs=3)
            )
            await s.commit()
        v3 = await create_intent(r.run_id, t_fri, scope, "verify", 20, fp, t_scan, db=adb)
        assert v3 is not None and v3.seq == 3
        tv3 = await mark_dispatching(v3.intent_id, datetime(2026, 12, 11, 18, 10, 0, tzinfo=CN_TZ), db=adb)
        assert tv3 is not None
        res_cap = await acquire_run(
            t_fri, scope, "cn", datetime(2026, 12, 11, 18, 10, 0, tzinfo=CN_TZ), win_fri, 3600,
            intent=IntentOrigin(v3.intent_id, tv3, 20, fp, t_fri, scope, "verify"),
            cutoff=CUTOFF_OK, db=adb,
        )
        assert res_cap.outcome == "intent_retired" and res_cap.retire_reason == "cap_reached"

        # Window closed -> retired / window_closed.
        v4 = await create_intent(r.run_id, t_fri, scope, "verify", 20, fp, t_scan, db=adb)
        assert v4 is not None
        tv4 = await mark_dispatching(v4.intent_id, win_fri, db=adb)
        assert tv4 is not None
        res_win = await acquire_run(
            t_fri, scope, "cn", win_fri, win_fri, 3600,
            intent=IntentOrigin(v4.intent_id, tv4, 20, fp, t_fri, scope, "verify"),
            cutoff=CUTOFF_OK, db=adb,
        )
        assert res_win.outcome == "intent_retired" and res_win.retire_reason == "window_closed"

        # expire_intents respects Friday -> Monday 00:00 CN weekend window!
        v5 = await create_intent(r.run_id, t_fri, scope, "verify", 20, fp, t_scan, db=adb)
        assert v5 is not None
        # Still open on Saturday 10:00 CN and Sunday 23:59:59 CN!
        assert await expire_intents(datetime(2026, 12, 12, 10, 0, 0, tzinfo=CN_TZ), db=adb) == []
        assert await expire_intents(datetime(2026, 12, 13, 23, 59, 59, tzinfo=CN_TZ), db=adb) == []
        # Closed at Monday 00:00:00 CN!
        exp = await expire_intents(datetime(2026, 12, 14, 0, 0, 0, tzinfo=CN_TZ), db=adb)
        assert exp == [v5.intent_id]
        async with adb.analytics_session() as s:
            row5 = await s.get(DailyIndicatorRetryIntent, v5.intent_id)
            assert row5 is not None and row5.state == "expired"
    finally:
        await adb.dispose_analytics_engine()


# ---- 4. Roster atomic publish, CAS, ratchet, seeding, and overrides ---------


async def test_roster_lifecycle_discard_deadline_hash_and_cas_ratchet_override(tmp_path: Path):
    adb, db_path = await _make_adb(tmp_path)
    try:
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)
        acq = await acquire_run(
            SESSION_T, "scope:cn_stock:exchange", "cn", t0, WINDOW_END_T, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert acq.run_id and acq.run_token

        # 1. Multi-batch append (> 500 rows) + discard_building_roster in <= 500-row batches.
        big_members = [RosterMember("cn_stock", f"{600000 + i:06d}.SH", "SSE") for i in range(620)]
        rhash_big = compute_roster_hash(big_members)
        await begin_roster(acq.run_id, acq.run_token, len(big_members), rhash_big, t0, cutoff=CUTOFF_OK, db=adb)
        inserted = await append_roster_batch(acq.run_id, acq.run_token, big_members, t0, cutoff=CUTOFF_OK, db=adb)
        assert inserted == 620

        # Publish past run_deadline_at (with valid lease up to finalize_by) ->
        # RunDeadlineExceededError AND roster stays 'building'!
        assert acq.run_deadline_at is not None and acq.finalize_by is not None
        async with adb.analytics_session() as s:
            await s.execute(
                update(DailyIndicatorRun)
                .where(DailyIndicatorRun.run_id == acq.run_id)
                .values(lease_until=acq.finalize_by)
            )
            await s.commit()
        with pytest.raises(RunDeadlineExceededError):
            await publish_roster(
                acq.run_id, acq.run_token, acq.run_deadline_at, cutoff=CUTOFF_OK, db=adb
            )
        async with adb.analytics_session() as s:
            r_check = await s.get(DailyIndicatorRun, acq.run_id)
            assert r_check is not None and r_check.roster_state == "building"

        # Discard drains all 620 members in batches and resets roster_state='none'.
        deleted = await discard_building_roster(acq.run_id, acq.run_token, t0, db=adb)
        assert deleted == 620
        async with adb.analytics_session() as s:
            cnt = (
                await s.execute(
                    select(func.count())
                    .select_from(DailyIndicatorRunMember)
                    .where(DailyIndicatorRunMember.run_id == acq.run_id)
                )
            ).scalar_one()
            r_check = await s.get(DailyIndicatorRun, acq.run_id)
            assert cnt == 0 and r_check is not None and r_check.roster_state == "none"

        # 2. Hash/count mismatch -> RosterInconsistentError and building roster discarded.
        small = [
            RosterMember("cn_stock", "600000.SH", "SSE"),
            RosterMember("cn_stock", "000001.SZ", "SZSE"),
        ]
        await begin_roster(acq.run_id, acq.run_token, 2, "0000000000000000", t0, cutoff=CUTOFF_OK, db=adb)
        await append_roster_batch(acq.run_id, acq.run_token, small, t0, cutoff=CUTOFF_OK, db=adb)
        with pytest.raises(RosterInconsistentError):
            await publish_roster(acq.run_id, acq.run_token, t0, cutoff=CUTOFF_OK, db=adb)
        async with adb.analytics_session() as s:
            r_check = await s.get(DailyIndicatorRun, acq.run_id)
            assert r_check is not None and r_check.roster_state == "none"

        # 3. First-run integer floor ratchet: SZSE floor 2700 -> effective_anchor = 2783, count=2700 -> anchor 2783!
        rhash_small = compute_roster_hash(small)
        await begin_roster(acq.run_id, acq.run_token, 2, rhash_small, t0, cutoff=CUTOFF_OK, db=adb)
        await append_roster_batch(acq.run_id, acq.run_token, small, t0, cutoff=CUTOFF_OK, db=adb)
        await publish_roster(
            acq.run_id,
            acq.run_token,
            t0,
            cutoff=CUTOFF_OK,
            owner_subject="subj-1",
            group_uuid="grp-uuid-1",
            anchor_cas=[
                RosterAnchorCas(
                    domain="cn_stock",
                    exchange="SZSE",
                    count=2700,
                    effective_anchor=(2700 * 100) // 97,  # 2783
                    anchor_seen=None,
                    config_seen_seen=None,
                    override_id_seen=None,
                )
            ],
            db=adb,
        )
        async with adb.analytics_session() as s:
            anc = (
                await s.execute(
                    select(AnalyticsMeta.value).where(AnalyticsMeta.key == "roster_anchor:cn_stock:SZSE")
                )
            ).scalar_one()
            r_check = await s.get(DailyIndicatorRun, acq.run_id)
            assert anc == 2783
            assert r_check is not None and r_check.roster_state == "ready"
            assert r_check.owner_subject == "subj-1" and r_check.group_uuid == "grp-uuid-1"

        # discard_building_roster MUST refuse to discard a 'ready' roster.
        with pytest.raises(RosterInconsistentError):
            await discard_building_roster(acq.run_id, acq.run_token, t0, db=adb)

        # 4. Config raised 2900 -> 3000 with count=2920: ratchet uses effective_anchor=3000 -> commits 3000!
        async with adb.analytics_session() as s:
            await s.execute(
                text(
                    "INSERT INTO analytics_meta (key, value) VALUES "
                    "('roster_anchor:cn_stock:SZSE', 2900), ('roster_config_seen:cn_stock:SZSE', 2900) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
                )
            )
            await s.commit()

        d2 = date(2026, 12, 15)
        t_d2 = datetime(2026, 12, 15, 15, 43, 0, tzinfo=CN_TZ)
        w_d2 = datetime(2026, 12, 16, 0, 0, 0, tzinfo=CN_TZ)
        acq2 = await acquire_run(
            d2, "scope:cn_stock:exchange", "cn", t_d2, w_d2, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert acq2.run_id and acq2.run_token
        await begin_roster(acq2.run_id, acq2.run_token, 2, rhash_small, t_d2, cutoff=CUTOFF_OK, db=adb)
        await append_roster_batch(acq2.run_id, acq2.run_token, small, t_d2, cutoff=CUTOFF_OK, db=adb)
        await publish_roster(
            acq2.run_id,
            acq2.run_token,
            t_d2,
            cutoff=CUTOFF_OK,
            anchor_cas=[
                RosterAnchorCas(
                    domain="cn_stock",
                    exchange="SZSE",
                    count=2920,
                    effective_anchor=3000,
                    anchor_seen=2900,
                    config_seen_seen=2900,
                    override_id_seen=None,
                    config_baseline_to_seed=3000,
                )
            ],
            db=adb,
        )
        async with adb.analytics_session() as s:
            meta = dict((await s.execute(select(AnalyticsMeta.key, AnalyticsMeta.value))).all())
            assert meta["roster_anchor:cn_stock:SZSE"] == 3000
            assert meta["roster_config_seen:cn_stock:SZSE"] == 3000

        # 4b. Config lowered 3000 -> 2800 with count=2850: ratchet uses effective_anchor=2800 -> commits 2850!
        d2b = date(2026, 12, 16)
        t_d2b = datetime(2026, 12, 16, 15, 43, 0, tzinfo=CN_TZ)
        w_d2b = datetime(2026, 12, 17, 0, 0, 0, tzinfo=CN_TZ)
        acq2b = await acquire_run(
            d2b, "scope:cn_stock:exchange", "cn", t_d2b, w_d2b, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert acq2b.run_id and acq2b.run_token
        await begin_roster(acq2b.run_id, acq2b.run_token, 2, rhash_small, t_d2b, cutoff=CUTOFF_OK, db=adb)
        await append_roster_batch(acq2b.run_id, acq2b.run_token, small, t_d2b, cutoff=CUTOFF_OK, db=adb)
        await publish_roster(
            acq2b.run_id,
            acq2b.run_token,
            t_d2b,
            cutoff=CUTOFF_OK,
            anchor_cas=[
                RosterAnchorCas(
                    domain="cn_stock",
                    exchange="SZSE",
                    count=2850,
                    effective_anchor=2800,
                    anchor_seen=3000,
                    config_seen_seen=3000,
                    override_id_seen=None,
                    config_baseline_to_seed=2800,
                )
            ],
            db=adb,
        )
        async with adb.analytics_session() as s:
            meta = dict((await s.execute(select(AnalyticsMeta.key, AnalyticsMeta.value))).all())
            assert meta["roster_anchor:cn_stock:SZSE"] == 2850
            assert meta["roster_config_seen:cn_stock:SZSE"] == 2800

        # 5. Concurrent override created between validation and publish -> RosterStateChangedError,
        #    anchors & override stay at script's values, building roster discarded!
        d3 = date(2026, 12, 17)
        t_d3 = datetime(2026, 12, 17, 15, 43, 0, tzinfo=CN_TZ)
        w_d3 = datetime(2026, 12, 18, 0, 0, 0, tzinfo=CN_TZ)
        acq3 = await acquire_run(
            d3, "scope:cn_stock:exchange", "cn", t_d3, w_d3, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert acq3.run_id and acq3.run_token
        await begin_roster(acq3.run_id, acq3.run_token, 2, rhash_small, t_d3, cutoff=CUTOFF_OK, db=adb)
        await append_roster_batch(acq3.run_id, acq3.run_token, small, t_d3, cutoff=CUTOFF_OK, db=adb)

        ov = create_roster_override(
            db_path,
            scope_key="scope:cn_stock:exchange",
            exchange="SZSE",
            count=2800,
            reason="verified delistings",
            by="alice",
            config_baseline_value=2800,
        )
        with pytest.raises(RosterStateChangedError):
            await publish_roster(
                acq3.run_id,
                acq3.run_token,
                t_d3,
                cutoff=CUTOFF_OK,
                anchor_cas=[
                    RosterAnchorCas(
                        domain="cn_stock",
                        exchange="SZSE",
                        count=2950,
                        effective_anchor=2850,
                        anchor_seen=2850,
                        config_seen_seen=2800,
                        override_id_seen=None,
                    )
                ],
                db=adb,
            )
        async with adb.analytics_session() as s:
            meta = dict((await s.execute(select(AnalyticsMeta.key, AnalyticsMeta.value))).all())
            ov_row = await s.get(DailyIndicatorRosterOverride, ov.override_id)
            r3 = await s.get(DailyIndicatorRun, acq3.run_id)
            assert meta["roster_anchor:cn_stock:SZSE"] == 2800
            assert ov_row is not None and ov_row.consumed_by_run_id is None
            assert r3 is not None and r3.roster_state == "none"

        # 6. Next validation sees override and consumes it cleanly on publish!
        await begin_roster(acq3.run_id, acq3.run_token, 2, rhash_small, t_d3, cutoff=CUTOFF_OK, db=adb)
        await append_roster_batch(acq3.run_id, acq3.run_token, small, t_d3, cutoff=CUTOFF_OK, db=adb)
        await publish_roster(
            acq3.run_id,
            acq3.run_token,
            t_d3,
            cutoff=CUTOFF_OK,
            anchor_cas=[
                RosterAnchorCas(
                    domain="cn_stock",
                    exchange="SZSE",
                    count=2800,
                    effective_anchor=2800,
                    anchor_seen=2800,
                    config_seen_seen=2800,
                    override_id_seen=ov.override_id,
                )
            ],
            db=adb,
        )
        async with adb.analytics_session() as s:
            ov_row = await s.get(DailyIndicatorRosterOverride, ov.override_id)
            meta = dict((await s.execute(select(AnalyticsMeta.key, AnalyticsMeta.value))).all())
            assert ov_row is not None and ov_row.consumed_by_run_id == acq3.run_id
            assert meta["roster_anchor:cn_stock:SZSE"] == 2800
            assert meta["roster_config_seen:cn_stock:SZSE"] == 2800
    finally:
        await adb.dispose_analytics_engine()


# ---- 5. 4-tier finality upsert, 6 rules, day_stats, batching & 12k cap ------


async def test_upsert_indicators_4_tier_6_rules_superset_gapped_is_not_and_explicit_session_date(
    tmp_path: Path,
):
    adb, _ = await _make_adb(tmp_path)
    try:
        t_fri = date(2026, 12, 11)
        win_fri = datetime(2026, 12, 14, 0, 0, 0, tzinfo=CN_TZ)
        t_1540 = datetime(2026, 12, 11, 15, 40, 0, tzinfo=CN_TZ)
        t_1545 = datetime(2026, 12, 11, 15, 45, 0, tzinfo=CN_TZ)
        t_1550 = datetime(2026, 12, 11, 15, 50, 0, tzinfo=CN_TZ)
        t_1759 = datetime(2026, 12, 11, 17, 59, 59, tzinfo=CN_TZ)
        t_1800 = datetime(2026, 12, 11, 18, 0, 0, tzinfo=CN_TZ)
        t_sat = datetime(2026, 12, 12, 10, 0, 0, tzinfo=CN_TZ)

        acq = await acquire_run(
            t_fri, "scope:cn_stock:catalogue", "cn", t_1540, win_fri, 7200, cutoff=CUTOFF_OK, db=adb
        )
        assert acq.run_id and acq.run_token
        rid, rtok = acq.run_id, acq.run_token

        # 1. Stale insert -> Rule 3 stale advance (later last_bar_date updates; earlier ignored).
        res1 = await upsert_indicators(
            rid,
            rtok,
            [_make_row("600000.SH", session_date=t_fri, is_fresh=False, last_bar_date=date(2026, 12, 9))],
            t_1540,
            cutoff=CUTOFF_OK,
            db=adb,
        )
        assert res1.written == 1
        # day_stats: stale increments rows ONLY, NEVER provisional_rows or reconciled_rows!
        async with adb.analytics_session() as s:
            ds = await s.get(DailyIndicatorDayStats, (t_fri, "cn_stock"))
            assert ds is not None and (ds.rows, ds.provisional_rows, ds.reconciled_rows) == (1, 0, 0)

        # Earlier/same stale date -> 0 written; later stale date -> 1 written.
        rev_s = await _get_revision(adb)
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600000.SH", session_date=t_fri, is_fresh=False, last_bar_date=date(2026, 12, 8))],
                t_1540, cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 0
        assert await _get_revision(adb) == rev_s
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600000.SH", session_date=t_fri, is_fresh=False, last_bar_date=date(2026, 12, 10))],
                t_1540, cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 1

        # 2. Rule 2: stale -> fresh provisional (0) at 15:40.
        fp1 = "1111111111111111"
        fp2 = "2222222222222222"
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600000.SH", session_date=t_fri, is_fresh=True, bar_fp=fp1, read_at=t_1540, slope20=0.5, rsrs_z120=None, gapped=True)],
                t_1540, cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 1
        async with adb.analytics_session() as s:
            ds = await s.get(DailyIndicatorDayStats, (t_fri, "cn_stock"))
            assert ds is not None and (ds.rows, ds.provisional_rows, ds.reconciled_rows) == (1, 1, 0)

        # Exact replay -> 0 written AND snapshot_revision unchanged!
        rev_p = await _get_revision(adb)
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600000.SH", session_date=t_fri, is_fresh=True, bar_fp=fp1, read_at=t_1540, slope20=0.5, rsrs_z120=None, gapped=True)],
                t_1540, cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 0
        assert await _get_revision(adb) == rev_p

        # Early same-fp re-read (+5 min < 600s): stays finality=0 AND preserves original read_at (15:40)!
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600000.SH", session_date=t_fri, is_fresh=True, bar_fp=fp1, read_at=t_1545, slope20=0.5, rsrs_z120=None, gapped=True)],
                t_1540 + timedelta(seconds=10), cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 0
        # Therefore +10 min from original 15:40 (at 15:50) reconciles 0 -> 1, keeping read_at=15:40!
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600000.SH", session_date=t_fri, is_fresh=True, bar_fp=fp1, read_at=t_1550, slope20=0.5, rsrs_z120=None, gapped=True)],
                t_1540 + timedelta(seconds=20), cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 1
        async with adb.analytics_session() as s:
            row_db = await s.get(DailyIndicator, (t_fri, "cn_stock", "600000.SH"))
            ds = await s.get(DailyIndicatorDayStats, (t_fri, "cn_stock"))
            assert row_db is not None
            assert row_db.finality == FINALITY_RECONCILED
            assert row_db.read_at == t_1540.astimezone(UTC).replace(tzinfo=None)
            assert ds is not None and (ds.rows, ds.provisional_rows, ds.reconciled_rows) == (1, 0, 1)

        # 3. Rule 4: provisional refresh on a second code (different newer fp overwrites; older ignored).
        await upsert_indicators(
            rid, rtok,
            [_make_row("600001.SH", session_date=t_fri, bar_fp=fp1, read_at=t_1545, close=10.0)],
            t_1540 + timedelta(seconds=25), cutoff=CUTOFF_OK, db=adb,
        )
        # Older read (15:40 < 15:45) rejected; newer read (15:50 > 15:45) overwrites.
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600001.SH", session_date=t_fri, bar_fp=fp2, read_at=t_1540, close=9.0)],
                t_1540 + timedelta(seconds=26), cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 0
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600001.SH", session_date=t_fri, bar_fp=fp2, read_at=t_1550, close=11.0)],
                t_1540 + timedelta(seconds=27), cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 1
        async with adb.analytics_session() as s:
            r601 = await s.get(DailyIndicator, (t_fri, "cn_stock", "600001.SH"))
            assert r601 is not None and r601.bar_fp == fp2 and r601.close == 11.0

        # 4. Unconfirmed re-read (< 18:00, diff fp) MUST NOT overwrite finality=1 even with force_refresh!
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600000.SH", session_date=t_fri, bar_fp=fp2, read_at=t_1759, slope20=0.9, rsrs_z120=1.5, gapped=False)],
                t_1540 + timedelta(seconds=30), force_refresh=True, cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 0

        # 5. Rule 5 same-tier heal (finality=1): non-superset (drops slope20) REJECTED; superset heals!
        cand_fp2 = {("cn_stock", "600000.SH"): StoredFinality(0, fp2, t_1540, True, t_fri)}
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600000.SH", session_date=t_fri, bar_fp=fp2, read_at=t_1550, slope20=None, rsrs_z120=1.5, gapped=False)],
                t_1540 + timedelta(seconds=31), candidates=cand_fp2, cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 0
        # Superset with more non-null (rsrs_z120 filled) heals cleanly!
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600000.SH", session_date=t_fri, bar_fp=fp2, read_at=t_1550, slope20=0.6, rsrs_z120=1.5, gapped=True)],
                t_1540 + timedelta(seconds=32), candidates=cand_fp2, cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 1
        # Same nn + gapped 1 -> 0 heals via Rule 5!
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600000.SH", session_date=t_fri, bar_fp=fp2, read_at=t_1550, slope20=0.6, rsrs_z120=1.5, gapped=False)],
                t_1540 + timedelta(seconds=33), candidates=cand_fp2, cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 1

        # 6. Rule 6 force_refresh on ungapped row: MUST NOT introduce gapped=True!
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600000.SH", session_date=t_fri, bar_fp=fp2, read_at=t_1550, slope20=0.7, rsrs_z120=1.6, gapped=True)],
                t_1540 + timedelta(seconds=34), force_refresh=True, candidates=cand_fp2, cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 0
        # Ungapped -> ungapped with force_refresh=True succeeds!
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600000.SH", session_date=t_fri, bar_fp=fp2, read_at=t_1550, slope20=0.7, rsrs_z120=1.6, gapped=False)],
                t_1540 + timedelta(seconds=35), force_refresh=True, candidates=cand_fp2, cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 1

        # 7. Exact 17:59:59 -> 0 vs 18:00:00 -> 2, and Saturday 10:00 read for Friday T -> 2
        #    (proves session_date=t_fri is ALWAYS passed explicitly to next_finality!).
        await upsert_indicators(
            rid,
            rtok,
            [
                _make_row("600002.SH", session_date=t_fri, bar_fp=fp1, read_at=t_1759),
                _make_row("600003.SH", session_date=t_fri, bar_fp=fp1, read_at=t_1800),
                _make_row("600004.SH", session_date=t_fri, bar_fp=fp1, read_at=t_sat),
            ],
            t_1540 + timedelta(seconds=36),
            cutoff=CUTOFF_OK,
            db=adb,
        )
        async with adb.analytics_session() as s:
            r2 = await s.get(DailyIndicator, (t_fri, "cn_stock", "600002.SH"))
            r3 = await s.get(DailyIndicator, (t_fri, "cn_stock", "600003.SH"))
            r4 = await s.get(DailyIndicator, (t_fri, "cn_stock", "600004.SH"))
            assert r2 is not None and r2.finality == FINALITY_PROVISIONAL
            assert r3 is not None and r3.finality == FINALITY_VERIFIED
            assert r4 is not None and r4.finality == FINALITY_VERIFIED

        # 8. Rule 1 version upgrade: v1 -> v2 allowed at >= tier, rejected if tier drops (fresh -> stale);
        #    lower version (v1 against v2) NEVER overwrites even with force_refresh=True!
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600003.SH", session_date=t_fri, is_fresh=False, last_bar_date=date(2026, 12, 10), calc_version=2)],
                t_1540 + timedelta(seconds=37), force_refresh=True, cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 0
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600003.SH", session_date=t_fri, bar_fp=fp2, read_at=t_1800, calc_version=2, slope20=0.99)],
                t_1540 + timedelta(seconds=38), cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 1
        assert (
            await upsert_indicators(
                rid, rtok,
                [_make_row("600003.SH", session_date=t_fri, bar_fp=fp1, read_at=t_1800, calc_version=1, slope20=0.01)],
                t_1540 + timedelta(seconds=39), force_refresh=True, cutoff=CUTOFF_OK, db=adb,
            )
        ).written == 0
        async with adb.analytics_session() as s:
            r3_final = await s.get(DailyIndicator, (t_fri, "cn_stock", "600003.SH"))
            assert r3_final is not None and r3_final.calc_version == 2 and r3_final.slope20 == 0.99
    finally:
        await adb.dispose_analytics_engine()


async def test_upsert_indicators_batching_6300_rows_bind_cap_12000_cap_and_guards(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    try:
        t0 = datetime(2026, 12, 14, 18, 5, 0, tzinfo=CN_TZ)
        acq = await acquire_run(
            SESSION_T, "scope:cn_stock:exchange", "cn", t0, WINDOW_END_T, 3600, cutoff=CUTOFF_OK, db=adb
        )
        assert acq.run_id and acq.run_token and adb.engine is not None

        # Spy on EVERY SQL statement executed on the analytics engine to verify <= 900 binds
        # and <= 47 rows per indicator INSERT statement!
        max_binds_seen = [0]
        insert_stmts_seen: list[int] = []

        @event.listens_for(adb.engine.sync_engine, "before_cursor_execute")
        def _spy(_conn, _cursor, statement, parameters, _ctx, _executemany):
            if isinstance(parameters, (tuple, list, dict)):
                max_binds_seen[0] = max(max_binds_seen[0], len(parameters))
            if "INSERT INTO daily_indicators " in statement:
                n_binds = len(parameters) if isinstance(parameters, (tuple, list, dict)) else 0
                insert_stmts_seen.append(n_binds)

        rows_6300 = [
            _make_row(f"{600000 + i:06d}.SH", read_at=t0) for i in range(6300)
        ]
        res = await upsert_indicators(
            acq.run_id, acq.run_token, rows_6300, t0, cutoff=CUTOFF_OK, db=adb
        )
        assert res.written == 6300
        assert res.transactions == 13  # ceil(6300 / 500)
        assert max_binds_seen[0] <= MAX_BIND_PARAMS
        assert all(nb <= MAX_ROWS_PER_STMT * 19 for nb in insert_stmts_seen)
        assert max(insert_stmts_seen) == MAX_ROWS_PER_STMT * 19  # 893

        # 12,000 cap: set day_stats.rows = 11999; 2 new codes -> DateTypeCapExceededError,
        # 1 new code -> succeeds (reaches 12,000), updating existing code at 12,000 -> succeeds!
        async with adb.analytics_session() as s:
            await s.execute(
                update(DailyIndicatorDayStats)
                .where(
                    DailyIndicatorDayStats.session_date == SESSION_T,
                    DailyIndicatorDayStats.type == "cn_stock",
                )
                .values(rows=MAX_ROWS_PER_DATE_TYPE - 1)
            )
            await s.commit()

        with pytest.raises(DateTypeCapExceededError):
            await upsert_indicators(
                acq.run_id,
                acq.run_token,
                [_make_row("999001.SH", read_at=t0), _make_row("999002.SH", read_at=t0)],
                t0,
                cutoff=CUTOFF_OK,
                db=adb,
            )
        # Exactly 1 new code reaches 12,000 -> allowed.
        assert (
            await upsert_indicators(
                acq.run_id, acq.run_token, [_make_row("999001.SH", read_at=t0)], t0, cutoff=CUTOFF_OK, db=adb
            )
        ).written == 1
        # Updating an existing code at 12,000 -> allowed (0 new keys)!
        assert (
            await upsert_indicators(
                acq.run_id,
                acq.run_token,
                [_make_row("600000.SH", read_at=t0, calc_version=2)],
                t0,
                cutoff=CUTOFF_OK,
                db=adb,
            )
        ).written == 1

        # Lease-expired guard, deadline guard (with live lease), & cutoff guard on upsert_indicators.
        assert acq.run_deadline_at is not None and acq.finalize_by is not None
        with pytest.raises(LostLeaseError):
            await upsert_indicators(
                acq.run_id, acq.run_token, [_make_row("600000.SH", read_at=t0)],
                acq.run_deadline_at, cutoff=CUTOFF_OK, db=adb,
            )
        async with adb.analytics_session() as s:
            await s.execute(
                update(DailyIndicatorRun)
                .where(DailyIndicatorRun.run_id == acq.run_id)
                .values(lease_until=acq.finalize_by)
            )
            await s.commit()
        with pytest.raises(RunDeadlineExceededError):
            await upsert_indicators(
                acq.run_id, acq.run_token, [_make_row("600000.SH", read_at=t0)],
                acq.run_deadline_at, cutoff=CUTOFF_OK, db=adb,
            )
        with pytest.raises(ExpiredSessionError):
            await upsert_indicators(
                acq.run_id, acq.run_token, [_make_row("600000.SH", read_at=t0)],
                t0, cutoff=SESSION_T + timedelta(days=1), db=adb,
            )
    finally:
        await adb.dispose_analytics_engine()


# ---- 6. finish_run D9 priority ①->④, refresh_settled_covered, busy/full ----


async def test_finish_run_d9_terminal_priority_and_finalize_by_window(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    try:
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)
        t_ver = datetime(2026, 12, 14, 18, 5, 0, tzinfo=CN_TZ)

        # Priority ①a: No ready roster -> scan_lock_timeout / roster_not_ready (NEVER failed/timeout!).
        r1 = await acquire_run(
            SESSION_T, "code:cn_stock:600010.SH", "cn", t0, WINDOW_END_T, 900, cutoff=CUTOFF_OK, db=adb
        )
        assert r1.run_id and r1.run_token
        f1 = await finish_run(
            r1.run_id, r1.run_token, t0 + timedelta(seconds=10),
            stop_reason="timeout", lock_wait_timed_out=True, cutoff=CUTOFF_OK, db=adb,
        )
        assert (f1.status, f1.error_code) == ("failed", "scan_lock_timeout")

        r1b = await acquire_run(
            SESSION_T, "code:cn_stock:600011.SH", "cn", t0, WINDOW_END_T, 900, cutoff=CUTOFF_OK, db=adb
        )
        assert r1b.run_id and r1b.run_token
        f1b = await finish_run(
            r1b.run_id, r1b.run_token, t0 + timedelta(seconds=10),
            stop_reason="timeout", cutoff=CUTOFF_OK, db=adb,
        )
        assert (f1b.status, f1b.error_code) == ("failed", "roster_not_ready")

        # Priority ②: Inherited ready roster (expected=200, fresh=80, provisional=80) + timeout/lock_wait
        # -> MUST be failed / source_incomplete (NOT unreconciled, NOT scan_lock_timeout!).
        r2 = await acquire_run(
            SESSION_T, "codes:deadbeef0001", "cn", t0, WINDOW_END_T, 900, cutoff=CUTOFF_OK, db=adb
        )
        assert r2.run_id and r2.run_token
        m200 = [RosterMember("cn_stock", f"{601000 + i:06d}.SH", "SSE") for i in range(200)]
        await _publish_simple_roster(adb, r2.run_id, r2.run_token, m200, t0)
        await upsert_indicators(
            r2.run_id,
            r2.run_token,
            [_make_row(m200[i].code, read_at=t0) for i in range(80)],
            t0,
            cutoff=CUTOFF_OK,
            db=adb,
        )
        # Priority ① hard failure beats ② source_incomplete & ③ provisional!
        f2_hard = await finish_run(
            r2.run_id,
            r2.run_token,
            t0 + timedelta(seconds=10),
            hard_error_code="rate_limit_unavailable",
            error="sqlite fail at /srv/data/analytics.db?token=abc Bearer secret123",
            cutoff=CUTOFF_OK,
            db=adb,
        )
        assert (f2_hard.status, f2_hard.error_code) == ("failed", "rate_limit_unavailable")
        assert f2_hard.expected == 200 and f2_hard.fresh == 80 and f2_hard.provisional == 80
        assert f2_hard.error is not None
        assert "/srv/data/analytics.db" not in f2_hard.error
        assert "secret123" not in f2_hard.error

        # Re-acquire same scope (inherits ready 200 roster with 80 fresh); stop via lock_wait_timed_out!
        r2b = await acquire_run(
            SESSION_T, "codes:deadbeef0001", "cn", t0 + timedelta(seconds=15), WINDOW_END_T, 900,
            cutoff=CUTOFF_OK, db=adb,
        )
        assert r2b.run_id and r2b.run_token and r2b.run_deadline_at and r2b.finalize_by
        # Advance lease up to finalize_by so finish_run works AFTER run_deadline_at but BEFORE finalize_by!
        t_after_dl = r2b.run_deadline_at + timedelta(seconds=30)
        async with adb.analytics_session() as s:
            await s.execute(
                update(DailyIndicatorRun)
                .where(DailyIndicatorRun.run_id == r2b.run_id)
                .values(lease_until=r2b.finalize_by)
            )
            await s.commit()
        f2b = await finish_run(
            r2b.run_id,
            r2b.run_token,
            t_after_dl,
            lock_wait_timed_out=True,
            cutoff=CUTOFF_OK,
            db=adb,
        )
        assert (f2b.status, f2b.error_code) == ("failed", "source_incomplete")
        assert f2b.error is not None and "timeout" in f2b.error

        # At/after finalize_by -> RunDeadlineExceededError!
        r2c = await acquire_run(
            SESSION_T, "code:cn_stock:600012.SH", "cn", t0, WINDOW_END_T, 900, cutoff=CUTOFF_OK, db=adb
        )
        assert r2c.run_id and r2c.run_token and r2c.finalize_by
        async with adb.analytics_session() as s:
            await s.execute(
                update(DailyIndicatorRun)
                .where(DailyIndicatorRun.run_id == r2c.run_id)
                .values(lease_until=r2c.finalize_by + timedelta(seconds=10))
            )
            await s.commit()
        with pytest.raises(RunDeadlineExceededError):
            await finish_run(
                r2c.run_id, r2c.run_token, r2c.finalize_by, cutoff=CUTOFF_OK, db=adb
            )

        # Priority ③: provisional rows remain -> unreconciled with stop_reason error_code.
        r3 = await acquire_run(
            SESSION_T, "code:cn_stock:600013.SH", "cn", t0, WINDOW_END_T, 900, cutoff=CUTOFF_OK, db=adb
        )
        assert r3.run_id and r3.run_token
        await _publish_simple_roster(
            adb, r3.run_id, r3.run_token, [RosterMember("cn_stock", "600013.SH", "SSE")], t0
        )
        await upsert_indicators(
            r3.run_id, r3.run_token, [_make_row("600013.SH", read_at=t0)], t0, cutoff=CUTOFF_OK, db=adb
        )
        f3 = await finish_run(
            r3.run_id, r3.run_token, t0 + timedelta(seconds=10),
            stop_reason="request_budget", cutoff=CUTOFF_OK, db=adb,
        )
        assert (f3.status, f3.error_code) == ("unreconciled", "request_budget")
        assert f3.verified_at is None

        # Priority ④a: single halted stock (stale row only) -> partial, provisional=0 (NOT unreconciled!).
        r4 = await acquire_run(
            SESSION_T, "code:cn_stock:600014.SH", "cn", t0, WINDOW_END_T, 900, cutoff=CUTOFF_OK, db=adb
        )
        assert r4.run_id and r4.run_token
        await _publish_simple_roster(
            adb, r4.run_id, r4.run_token, [RosterMember("cn_stock", "600014.SH", "SSE")], t0
        )
        await upsert_indicators(
            r4.run_id, r4.run_token,
            [_make_row("600014.SH", is_fresh=False, last_bar_date=date(2026, 12, 11))],
            t0, cutoff=CUTOFF_OK, db=adb,
        )
        f4 = await finish_run(
            r4.run_id, r4.run_token, t0 + timedelta(seconds=10), cutoff=CUTOFF_OK, db=adb
        )
        assert f4.status == "partial" and f4.provisional == 0 and f4.stale == 1

        # Priority ④b: 100 members with 95 fresh (finality=2), 4 stale, 1 missing -> complete + verified_at!
        r5 = await acquire_run(
            SESSION_T, "codes:deadbeef0005", "cn", t_ver, WINDOW_END_T, 900, cutoff=CUTOFF_OK, db=adb
        )
        assert r5.run_id and r5.run_token
        m100 = [RosterMember("cn_stock", f"{602000 + i:06d}.SH", "SSE") for i in range(100)]
        await _publish_simple_roster(adb, r5.run_id, r5.run_token, m100, t_ver)
        rows_100 = [_make_row(m100[i].code, read_at=t_ver) for i in range(95)] + [
            _make_row(m100[i].code, is_fresh=False, last_bar_date=date(2026, 12, 11))
            for i in range(95, 99)
        ]
        await upsert_indicators(r5.run_id, r5.run_token, rows_100, t_ver, cutoff=CUTOFF_OK, db=adb)
        f5 = await finish_run(
            r5.run_id, r5.run_token, t_ver + timedelta(seconds=10), cutoff=CUTOFF_OK, db=adb
        )
        assert f5.status == "complete" and f5.verified == 95 and f5.verified_at is not None

        # Verify sanitize_error helper directly too.
        assert "[redacted]" in (sanitize_error("https://x.test/a?api_key=123") or "")
        assert len(sanitize_error("x" * 700) or "") == 500
    finally:
        await adb.dispose_analytics_engine()


async def test_refresh_settled_covered_preference_targeted_provisional_and_cutoff_delete_only(
    tmp_path: Path,
):
    adb, _ = await _make_adb(tmp_path)
    try:
        t_ver = datetime(2026, 12, 14, 18, 5, 0, tzinfo=CN_TZ)
        t_pre = datetime(2026, 12, 14, 15, 45, 0, tzinfo=CN_TZ)

        # Catalogue finishes complete -> settled_covered points to catalogue.
        rc = await acquire_run(
            SESSION_T, "scope:cn_stock:catalogue", "cn", t_ver, WINDOW_END_T, 900, cutoff=CUTOFF_OK, db=adb
        )
        assert rc.run_id and rc.run_token
        await _publish_simple_roster(
            adb, rc.run_id, rc.run_token, [RosterMember("cn_stock", "600000.SH", "SSE")], t_ver
        )
        await upsert_indicators(
            rc.run_id, rc.run_token, [_make_row("600000.SH", read_at=t_ver)], t_ver, cutoff=CUTOFF_OK, db=adb
        )
        await finish_run(rc.run_id, rc.run_token, t_ver + timedelta(seconds=5), cutoff=CUTOFF_OK, db=adb)
        async with adb.analytics_session() as s:
            sc = await s.get(DailyIndicatorSettledCovered, ("cn_stock", SESSION_T))
            assert sc is not None and sc.scope_key == "scope:cn_stock:catalogue"

        # Exchange finishes partial -> preferred over catalogue!
        re_ = await acquire_run(
            SESSION_T, "scope:cn_stock:exchange", "cn", t_ver, WINDOW_END_T, 900, cutoff=CUTOFF_OK, db=adb
        )
        assert re_.run_id and re_.run_token
        await _publish_simple_roster(
            adb,
            re_.run_id,
            re_.run_token,
            [RosterMember("cn_stock", "600000.SH", "SSE"), RosterMember("cn_stock", "600099.SH", "SSE")],
            t_ver,
        )
        fin_ex = await finish_run(
            re_.run_id, re_.run_token, t_ver + timedelta(seconds=5), cutoff=CUTOFF_OK, db=adb
        )
        assert fin_ex.status == "partial"
        async with adb.analytics_session() as s:
            sc = await s.get(DailyIndicatorSettledCovered, ("cn_stock", SESSION_T))
            assert sc is not None and sc.scope_key == "scope:cn_stock:exchange"

        # Targeted run writes 1 provisional row -> deletes settled_covered in SAME tx!
        rt = await acquire_run(
            SESSION_T, "code:cn_stock:600099.SH", "cn", t_pre, WINDOW_END_T, 900, cutoff=CUTOFF_OK, db=adb
        )
        assert rt.run_id and rt.run_token
        await upsert_indicators(
            rt.run_id, rt.run_token, [_make_row("600099.SH", read_at=t_pre)], t_pre, cutoff=CUTOFF_OK, db=adb
        )
        async with adb.analytics_session() as s:
            assert await s.get(DailyIndicatorSettledCovered, ("cn_stock", SESSION_T)) is None

        # Reconcile that row at +10m -> restores settled_covered in SAME tx!
        await upsert_indicators(
            rt.run_id,
            rt.run_token,
            [_make_row("600099.SH", read_at=t_pre + timedelta(seconds=600))],
            t_pre + timedelta(seconds=5),
            cutoff=CUTOFF_OK,
            db=adb,
        )
        async with adb.analytics_session() as s:
            sc = await s.get(DailyIndicatorSettledCovered, ("cn_stock", SESSION_T))
            assert sc is not None and sc.scope_key == "scope:cn_stock:exchange"

        # T < cutoff: refresh_settled_covered is delete-only and NEVER inserts!
        assert (
            await refresh_settled_covered(
                SESSION_T, "cn_stock", cutoff=SESSION_T + timedelta(days=1), db=adb
            )
            is False
        )
        async with adb.analytics_session() as s:
            assert await s.get(DailyIndicatorSettledCovered, ("cn_stock", SESSION_T)) is None
    finally:
        await adb.dispose_analytics_engine()


async def test_shared_deadline_busy_retry_real_sqlite_full_and_best_effort(tmp_path: Path):
    adb, db_path = await _make_adb(tmp_path)
    try:
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)

        # 1. External BEGIN IMMEDIATE writer + short 0.35s deadline:
        #    busy_timeout <= 350ms, < 1s remaining stops retrying -> DbBusyError within deadline!
        blocker = sqlite3.connect(str(db_path), isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        try:
            start = time.monotonic()
            with pytest.raises(DbBusyError):
                await acquire_run(
                    SESSION_T,
                    "code:cn_stock:600050.SH",
                    "cn",
                    t0,
                    WINDOW_END_T,
                    900,
                    cutoff=CUTOFF_OK,
                    db=adb,
                    deadline=start + 0.35,
                )
            elapsed = time.monotonic() - start
            assert elapsed < 1.2
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()

        # 2. Max 3 attempts with ample deadline (injected instant SQLITE_BUSY -> succeeds on 3rd,
        #    and fails with DbBusyError after 3 failed attempts).
        r = await acquire_run(
            SESSION_T, "code:cn_stock:600051.SH", "cn", t0, WINDOW_END_T, 900, cutoff=CUTOFF_OK, db=adb
        )
        assert r.run_id and r.run_token

        attempts_seen = [0]

        async with adb.analytics_session() as s:
            orig_exec = s.execute

            async def _flaky_exec(stmt, *args, **kwargs):
                if str(stmt).strip().upper() == "BEGIN IMMEDIATE":
                    attempts_seen[0] += 1
                    if attempts_seen[0] <= 2:
                        raise sqlite3.OperationalError("database is locked")
                return await orig_exec(stmt, *args, **kwargs)

            s.execute = _flaky_exec  # type: ignore[method-assign]
            hb = await heartbeat(
                r.run_id, r.run_token, t0 + timedelta(seconds=10),
                session=s, deadline=time.monotonic() + 10.0,
            )
            assert hb is not None and attempts_seen[0] == 3

        # 3 consecutive busy errors -> DbBusyError on attempt 3!
        fail_attempts = [0]
        async with adb.analytics_session() as s:
            orig_exec2 = s.execute

            async def _always_busy(stmt, *args, **kwargs):
                if str(stmt).strip().upper() == "BEGIN IMMEDIATE":
                    fail_attempts[0] += 1
                    raise sqlite3.OperationalError("database is locked")
                return await orig_exec2(stmt, *args, **kwargs)

            s.execute = _always_busy  # type: ignore[method-assign]
            with pytest.raises(DbBusyError):
                await heartbeat(
                    r.run_id, r.run_token, t0 + timedelta(seconds=20),
                    session=s, deadline=time.monotonic() + 10.0,
                )
            assert fail_attempts[0] == 3

        # 3. Real SQLITE_FULL via PRAGMA max_page_count -> DiskFullError (no busy retry!)
        #    and write_terminal_best_effort handles errors cleanly without raising.
        full_db, full_path = await _make_adb(tmp_path, name="full.db")
        try:
            rf = await acquire_run(
                SESSION_T, "scope:cn_stock:catalogue", "cn", t0, WINDOW_END_T, 900,
                cutoff=CUTOFF_OK, db=full_db,
            )
            assert rf.run_id and rf.run_token
            # Cap database pages to current page count so a large batch hits real SQLITE_FULL.
            async with full_db.analytics_session() as s:
                cur_pages = int((await s.execute(text("PRAGMA page_count"))).scalar_one())
                await s.execute(text(f"PRAGMA max_page_count = {cur_pages}"))
                big_rows = [_make_row(f"{605000 + i:06d}.SH", read_at=t0) for i in range(400)]
                with pytest.raises(DiskFullError):
                    await upsert_indicators(
                        rf.run_id, rf.run_token, big_rows, t0,
                        cutoff=CUTOFF_OK, session=s, deadline=time.monotonic() + 5.0,
                    )
                # Best-effort terminal write under normal connection succeeds with failed/disk_full!
            be = await write_terminal_best_effort(
                rf.run_id, rf.run_token, t0 + timedelta(seconds=5),
                hard_error_code="disk_full", error="disk full", cutoff=CUTOFF_OK, db=full_db,
            )
            assert be is not None and be.status == "failed" and be.error_code == "disk_full"
            # Best-effort on already-finished run (lost lease) returns None without raising!
            assert (
                await write_terminal_best_effort(
                    rf.run_id, rf.run_token, t0 + timedelta(seconds=6),
                    hard_error_code="disk_full", cutoff=CUTOFF_OK, db=full_db,
                )
                is None
            )
            # Also verify record_non_session helper.
            ns_id = await record_non_session(
                date(2026, 12, 12), "scope:cn_stock:exchange", "cn", t0, cutoff=CUTOFF_OK, db=full_db
            )
            assert ns_id > 0
        finally:
            await full_db.dispose_analytics_engine()
            assert full_path.exists()
    finally:
        await adb.dispose_analytics_engine()


# ---- 7. T-100 regressions: real writer contention, elapsed deadline, D9 -----


def _hold_write_lock_for(db_path: Path, hold_s: float) -> tuple[threading.Event, threading.Thread]:
    """Start a real SQLite ``BEGIN IMMEDIATE`` writer thread for ``hold_s`` seconds."""
    acquired = threading.Event()

    def _worker() -> None:
        conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            acquired.set()
            time.sleep(hold_s)
            conn.execute("ROLLBACK")
        finally:
            conn.close()

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    assert acquired.wait(timeout=5.0)
    return acquired, thread


async def test_writer_contention_across_lease_expiry_and_as_of_cutoff_refreshes_post_lock_time(
    tmp_path: Path,
):
    """T-100 High regression:
    1. Holding a real SQLite write lock across lease expiry MUST cause
       ``heartbeat(holding_lock=True)`` to fail with ``LostLeaseError`` rather
       than resurrecting either the run lease or scan lock.
    2. Holding a real SQLite write lock across the as-of window cutoff MUST
       cause an intent-bearing ``acquire_run`` to retire the intent as
       ``window_closed`` (no claim, no ``reconcile_runs`` increment) and plain
       ``acquire_run`` to return ``window_closed`` with zero writes.
    """
    adb, db_path = await _make_adb(tmp_path)
    try:
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)
        fp = "aaaa1111bbbb2222"

        # --- Part 1: Heartbeat across real writer lock held past lease expiry ---
        a = await acquire_run(
            SESSION_T, "scope:cn_stock:exchange", "cn", t0, WINDOW_END_T, 1800,
            job_id=1, job_fingerprint=fp, cutoff=CUTOFF_OK, db=adb,
        )
        assert a.run_id and a.run_token
        la = await acquire_lock(SCAN_LOCK_NAME, a.run_id, a.run_token, t0, db=adb)
        assert la.acquired is True

        # Set BOTH run lease and scan lock to expire 0.20 s after call_now.
        call_now = t0 + timedelta(seconds=10)
        exp_utc = (call_now + timedelta(milliseconds=200)).astimezone(UTC).replace(tzinfo=None)
        async with adb.analytics_session() as s:
            await s.execute(
                update(DailyIndicatorRun)
                .where(DailyIndicatorRun.run_id == a.run_id)
                .values(lease_until=exp_utc)
            )
            await s.execute(
                update(AnalyticsLock)
                .where(AnalyticsLock.name == SCAN_LOCK_NAME)
                .values(lease_until=exp_utc)
            )
            await s.commit()

        # Hold a real SQLite write lock for 0.45 s (> 0.20 s expiry)!
        _, lock_thread = _hold_write_lock_for(db_path, hold_s=0.45)
        try:
            with pytest.raises(LostLeaseError):
                await heartbeat(a.run_id, a.run_token, call_now, holding_lock=True, db=adb)
        finally:
            lock_thread.join(timeout=5.0)

        # Neither run lease nor scan lock was resurrected!
        async with adb.analytics_session() as s:
            run_row = await s.get(DailyIndicatorRun, a.run_id)
            lock_row = await s.get(AnalyticsLock, SCAN_LOCK_NAME)
            assert run_row is not None and run_row.lease_until == exp_utc
            assert lock_row is not None and lock_row.lease_until == exp_utc

        # --- Part 2: Intent acquire_run across real writer lock held past as-of window ---
        scope_i = "code:cn_stock:600000.SH"
        ri = await acquire_run(
            SESSION_T, scope_i, "cn", t0, WINDOW_END_T, 1800,
            job_id=2, job_fingerprint=fp, cutoff=CUTOFF_OK, db=adb,
        )
        assert ri.run_id and ri.run_token
        await _publish_simple_roster(
            adb, ri.run_id, ri.run_token, [RosterMember("cn_stock", "600000.SH", "SSE")], t0
        )
        await upsert_indicators(
            ri.run_id, ri.run_token, [_make_row("600000.SH", read_at=t0)], t0, cutoff=CUTOFF_OK, db=adb
        )
        fi = await finish_run(ri.run_id, ri.run_token, t0 + timedelta(seconds=5), cutoff=CUTOFF_OK, db=adb)
        assert fi.status == "unreconciled"

        intent = await create_intent(ri.run_id, SESSION_T, scope_i, "reconcile", 2, fp, t0, db=adb)
        assert intent is not None
        dtok = await mark_dispatching(intent.intent_id, t0 + timedelta(seconds=10), db=adb)
        assert dtok is not None
        origin = IntentOrigin(intent.intent_id, dtok, 2, fp, SESSION_T, scope_i, "reconcile")

        # Sample call_now 0.20 s BEFORE WINDOW_END_T, then hold a real write lock for 0.45 s!
        pre_cutoff_now = WINDOW_END_T - timedelta(milliseconds=200)
        _, lock_thread2 = _hold_write_lock_for(db_path, hold_s=0.45)
        try:
            acq_i = await acquire_run(
                SESSION_T,
                scope_i,
                "cn",
                pre_cutoff_now,
                WINDOW_END_T,
                1800,
                intent=origin,
                cutoff=CUTOFF_OK,
                db=adb,
            )
        finally:
            lock_thread2.join(timeout=5.0)

        assert acq_i.outcome == "intent_retired"
        assert acq_i.retire_reason == "window_closed"
        async with adb.analytics_session() as s:
            ir = await s.get(DailyIndicatorRetryIntent, intent.intent_id)
            rr = await s.get(DailyIndicatorRun, ri.run_id)
            assert ir is not None and ir.state == "retired" and ir.reject_reason == "window_closed"
            assert rr is not None and rr.status == "unreconciled"
            assert rr.reconcile_runs == 0 and rr.attempts == 1

        # --- Part 3: Plain acquire_run across real writer lock held past as-of window ---
        rev_before_plain = await _get_revision(adb)
        _, lock_thread3 = _hold_write_lock_for(db_path, hold_s=0.45)
        try:
            acq_plain = await acquire_run(
                SESSION_T,
                "code:cn_stock:600099.SH",
                "cn",
                pre_cutoff_now,
                WINDOW_END_T,
                1800,
                cutoff=CUTOFF_OK,
                db=adb,
            )
        finally:
            lock_thread3.join(timeout=5.0)
        assert acq_plain.outcome == "window_closed"
        assert await _get_revision(adb) == rev_before_plain
    finally:
        await adb.dispose_analytics_engine()


async def test_elapsed_operation_deadline_refuses_writes_before_and_after_lock(tmp_path: Path):
    """T-100 Deadline regression: an already-elapsed deadline (``monotonic() - 1``)
    or a deadline that elapses while waiting for ``BEGIN IMMEDIATE`` MUST abort
    cleanly with ``DbBusyError`` without committing any write."""
    adb, _ = await _make_adb(tmp_path)
    try:
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)
        past_deadline = time.monotonic() - 1.0

        # 1. acquire_run with already-elapsed deadline commits NOTHING!
        with pytest.raises(DbBusyError):
            await acquire_run(
                SESSION_T,
                "scope:cn_stock:exchange",
                "cn",
                t0,
                WINDOW_END_T,
                1800,
                cutoff=CUTOFF_OK,
                db=adb,
                deadline=past_deadline,
            )
        assert await _get_revision(adb) == 0
        async with adb.analytics_session() as s:
            assert (await s.execute(select(func.count()).select_from(DailyIndicatorRun))).scalar_one() == 0

        # Seed a live run to verify other writers also enforce elapsed deadline.
        r = await acquire_run(
            SESSION_T, "scope:cn_stock:exchange", "cn", t0, WINDOW_END_T, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert r.run_id and r.run_token
        rev_after_seed = await _get_revision(adb)

        with pytest.raises(DbBusyError):
            await heartbeat(r.run_id, r.run_token, t0, db=adb, deadline=past_deadline)
        with pytest.raises(DbBusyError):
            await acquire_lock(SCAN_LOCK_NAME, r.run_id, r.run_token, t0, db=adb, deadline=past_deadline)
        with pytest.raises(DbBusyError):
            await upsert_indicators(
                r.run_id, r.run_token, [_make_row("600000.SH", read_at=t0)], t0,
                cutoff=CUTOFF_OK, db=adb, deadline=past_deadline,
            )
        with pytest.raises(DbBusyError):
            await finish_run(r.run_id, r.run_token, t0, cutoff=CUTOFF_OK, db=adb, deadline=past_deadline)
        with pytest.raises(DbBusyError):
            await record_non_session(
                date(2026, 12, 12), "scope:cn_stock:exchange", "cn", t0,
                cutoff=CUTOFF_OK, db=adb, deadline=past_deadline,
            )
        assert await _get_revision(adb) == rev_after_seed

        # 2. Deadline elapses DURING BEGIN IMMEDIATE acquisition (simulated via advancing clock) ->
        #    post-lock check rolls back and raises DbBusyError without executing write!
        ticks = iter([100.0, 100.0, 100.0, 100.0, 100.5, 105.0, 105.0, 105.0])
        cur = [100.0]

        def _advancing_clock() -> float:
            try:
                cur[0] = next(ticks)
            except StopIteration:
                cur[0] = 105.0
            return cur[0]

        with pytest.raises(DbBusyError):
            await acquire_run(
                SESSION_T,
                "code:cn_stock:600088.SH",
                "cn",
                t0,
                WINDOW_END_T,
                1800,
                cutoff=CUTOFF_OK,
                db=adb,
                deadline=101.0,
                clock=_advancing_clock,
            )
        assert await _get_revision(adb) == rev_after_seed
    finally:
        await adb.dispose_analytics_engine()


async def test_finish_run_d9_precedence_ready_roster_overrides_explicit_no_roster_codes(
    tmp_path: Path,
):
    """T-100 D9 precedence regression: ``scan_lock_timeout`` and ``roster_not_ready``
    are valid ONLY when no ``ready`` roster exists. With a ``ready`` roster of 80/200
    fresh, passing either explicitly MUST yield ``failed / source_incomplete``; with
    a complete 10/10 ready roster, they yield ``complete`` with the stop reason."""
    adb, _ = await _make_adb(tmp_path)
    try:
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)
        t_ver = datetime(2026, 12, 14, 18, 5, 0, tzinfo=CN_TZ)

        # 1. Ready roster with 80/200 fresh + explicit hard_error_code="scan_lock_timeout" -> source_incomplete!
        r_slt = await acquire_run(
            SESSION_T, "codes:d9prec000001", "cn", t0, WINDOW_END_T, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert r_slt.run_id and r_slt.run_token
        m200 = [RosterMember("cn_stock", f"{603000 + i:06d}.SH", "SSE") for i in range(200)]
        await _publish_simple_roster(adb, r_slt.run_id, r_slt.run_token, m200, t0)
        await upsert_indicators(
            r_slt.run_id,
            r_slt.run_token,
            [_make_row(m200[i].code, read_at=t0) for i in range(80)],
            t0,
            cutoff=CUTOFF_OK,
            db=adb,
        )
        f_slt = await finish_run(
            r_slt.run_id,
            r_slt.run_token,
            t0 + timedelta(seconds=10),
            hard_error_code="scan_lock_timeout",
            cutoff=CUTOFF_OK,
            db=adb,
        )
        assert (f_slt.status, f_slt.error_code) == ("failed", "source_incomplete")
        assert f_slt.error is not None and "timeout" in f_slt.error

        # 2. Same inherited ready 80/200 roster + explicit hard_error_code="roster_not_ready" -> source_incomplete!
        r_rnr = await acquire_run(
            SESSION_T, "codes:d9prec000001", "cn", t0 + timedelta(seconds=15), WINDOW_END_T, 1800,
            cutoff=CUTOFF_OK, db=adb,
        )
        assert r_rnr.run_id and r_rnr.run_token
        f_rnr = await finish_run(
            r_rnr.run_id,
            r_rnr.run_token,
            t0 + timedelta(seconds=20),
            hard_error_code="roster_not_ready",
            stop_reason="cancelled",
            cutoff=CUTOFF_OK,
            db=adb,
        )
        assert (f_rnr.status, f_rnr.error_code) == ("failed", "source_incomplete")
        assert f_rnr.error is not None and "cancelled" in f_rnr.error

        # 3. Complete 10/10 ready roster + explicit scan_lock_timeout / roster_not_ready -> complete!
        r_ok = await acquire_run(
            SESSION_T, "codes:d9prec000002", "cn", t_ver, WINDOW_END_T, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert r_ok.run_id and r_ok.run_token
        m10 = [RosterMember("cn_stock", f"{604000 + i:06d}.SH", "SSE") for i in range(10)]
        await _publish_simple_roster(adb, r_ok.run_id, r_ok.run_token, m10, t_ver)
        await upsert_indicators(
            r_ok.run_id,
            r_ok.run_token,
            [_make_row(m.code, read_at=t_ver) for m in m10],
            t_ver,
            cutoff=CUTOFF_OK,
            db=adb,
        )
        f_ok = await finish_run(
            r_ok.run_id,
            r_ok.run_token,
            t_ver + timedelta(seconds=5),
            hard_error_code="scan_lock_timeout",
            cutoff=CUTOFF_OK,
            db=adb,
        )
        assert (f_ok.status, f_ok.error_code) == ("complete", "timeout")

        # 4. Without a ready roster, explicit scan_lock_timeout & roster_not_ready STILL produce Priority ①!
        r_no1 = await acquire_run(
            SESSION_T, "code:cn_stock:604901.SH", "cn", t0, WINDOW_END_T, 1800, cutoff=CUTOFF_OK, db=adb
        )
        r_no2 = await acquire_run(
            SESSION_T, "code:cn_stock:604902.SH", "cn", t0, WINDOW_END_T, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert r_no1.run_id and r_no1.run_token and r_no2.run_id and r_no2.run_token
        f_no1 = await finish_run(
            r_no1.run_id, r_no1.run_token, t0 + timedelta(seconds=5),
            hard_error_code="scan_lock_timeout", cutoff=CUTOFF_OK, db=adb,
        )
        f_no2 = await finish_run(
            r_no2.run_id, r_no2.run_token, t0 + timedelta(seconds=5),
            hard_error_code="roster_not_ready", cutoff=CUTOFF_OK, db=adb,
        )
        assert (f_no1.status, f_no1.error_code) == ("failed", "scan_lock_timeout")
        assert (f_no2.status, f_no2.error_code) == ("failed", "roster_not_ready")
    finally:
        await adb.dispose_analytics_engine()


async def test_deadline_expiry_during_availability_busy_timeout_and_commit_event(
    tmp_path: Path, monkeypatch
):
    """T-102 Deadline regression: expiring during ``ensure_available``, during
    ``set_busy_timeout``, or at the SQLAlchemy ``commit`` event (before native
    SQLite ``COMMIT``) MUST raise ``DbBusyError`` and persist zero rows."""
    import app.crud.daily_indicator as di_mod

    adb, _ = await _make_adb(tmp_path)
    try:
        assert adb.engine is not None
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)

        # (a) Expiry during ensure_available() -> pool checkout MUST NOT occur!
        cur_a = [100.0]
        checkouts_a = [0]

        def _count_checkout(_dbapi_conn, _conn_rec, _proxy):
            checkouts_a[0] += 1

        event.listen(adb.engine.sync_engine, "checkout", _count_checkout)
        orig_ensure = adb.ensure_available

        async def _expire_in_ensure() -> bool:
            ok = await orig_ensure()
            cur_a[0] = 200.0
            return ok

        monkeypatch.setattr(adb, "ensure_available", _expire_in_ensure)
        try:
            with pytest.raises(DbBusyError):
                await acquire_run(
                    SESSION_T,
                    "code:cn_stock:606001.SH",
                    "cn",
                    t0,
                    WINDOW_END_T,
                    1800,
                    cutoff=CUTOFF_OK,
                    db=adb,
                    deadline=101.0,
                    clock=lambda: cur_a[0],
                )
        finally:
            monkeypatch.undo()
            event.remove(adb.engine.sync_engine, "checkout", _count_checkout)
        assert checkouts_a[0] == 0
        assert await _get_revision(adb) == 0

        # (b) Expiry during awaited set_busy_timeout -> BEGIN IMMEDIATE MUST NOT be issued!
        cur_b = [100.0]
        begins_b = [0]

        def _count_begin(_conn, _cur, stmt, _params, _ctx, _em):
            if stmt.strip().upper() == "BEGIN IMMEDIATE":
                begins_b[0] += 1

        event.listen(adb.engine.sync_engine, "before_cursor_execute", _count_begin)
        orig_set_bt = di_mod.set_busy_timeout

        async def _expire_in_set_bt(conn, dl, **kwargs):
            res = await orig_set_bt(conn, dl, **kwargs)
            cur_b[0] = 200.0
            return res

        monkeypatch.setattr(di_mod, "set_busy_timeout", _expire_in_set_bt)
        try:
            with pytest.raises(DbBusyError):
                await acquire_run(
                    SESSION_T,
                    "code:cn_stock:606002.SH",
                    "cn",
                    t0,
                    WINDOW_END_T,
                    1800,
                    cutoff=CUTOFF_OK,
                    db=adb,
                    deadline=101.0,
                    clock=lambda: cur_b[0],
                )
        finally:
            monkeypatch.undo()
            event.remove(adb.engine.sync_engine, "before_cursor_execute", _count_begin)
        assert begins_b[0] == 0
        assert await _get_revision(adb) == 0

        # (c) Expiry at the SQLAlchemy engine 'commit' event (BEFORE native SQLite COMMIT) ->
        #     MUST NOT persist row, raises DbBusyError, rolls back cleanly & releases lock!
        cur_c = [100.0]
        commit_events_c = [0]

        def _expire_at_commit(_conn):
            commit_events_c[0] += 1
            cur_c[0] = 200.0

        event.listen(adb.engine.sync_engine, "commit", _expire_at_commit)
        try:
            with pytest.raises(DbBusyError):
                await acquire_run(
                    SESSION_T,
                    "code:cn_stock:606003.SH",
                    "cn",
                    t0,
                    WINDOW_END_T,
                    1800,
                    cutoff=CUTOFF_OK,
                    db=adb,
                    deadline=101.0,
                    clock=lambda: cur_c[0],
                )
        finally:
            event.remove(adb.engine.sync_engine, "commit", _expire_at_commit)

        assert commit_events_c[0] == 1
        assert await _get_revision(adb) == 0
        async with adb.analytics_session() as s:
            assert (
                await s.execute(select(func.count()).select_from(DailyIndicatorRun))
            ).scalar_one() == 0

        # Verify SQLite writer lock was cleanly rolled back: a fresh write succeeds immediately!
        ok = await acquire_run(
            SESSION_T, "code:cn_stock:606003.SH", "cn", t0, WINDOW_END_T, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert ok.outcome == "acquired"
    finally:
        await adb.dispose_analytics_engine()


async def test_shanghai_rollover_rejects_stale_explicit_cutoff_on_acquire_publish_and_upsert(
    tmp_path: Path,
):
    """T-102 Cutoff regression: passing a previous-day explicit ``cutoff`` after
    Asia/Shanghai midnight rollover MUST NOT bypass the fresh post-lock retention
    floor on ``acquire_run``, ``begin_roster``, ``append_roster_batch``,
    ``publish_roster``, or ``upsert_indicators``."""
    adb, db_path = await _make_adb(tmp_path)
    try:
        # With default retention=90d:
        # - On 2026-12-14 CN, cutoff is 2026-09-15 (so session_date=2026-09-15 is allowed).
        # - On 2026-12-15 00:00:00 CN, fresh cutoff advances to 2026-09-16 (2026-09-15 expired!).
        d_boundary = date(2026, 9, 15)
        prev_cutoff = date(2026, 9, 15)
        t_before = datetime(2026, 12, 14, 23, 59, 50, tzinfo=CN_TZ)
        t_after = datetime(2026, 12, 15, 0, 0, 1, tzinfo=CN_TZ)
        w_far = datetime(2026, 12, 16, 0, 0, 0, tzinfo=CN_TZ)

        # 1. Plain acquire_run after Shanghai rollover with stale explicit prev_cutoff -> expired_session!
        res_acq = await acquire_run(
            d_boundary,
            "code:cn_stock:607001.SH",
            "cn",
            t_after,
            w_far,
            1800,
            cutoff=prev_cutoff,
            db=adb,
        )
        assert res_acq.outcome == "expired_session"

        # 2. Real SQLite writer contention crossing Shanghai midnight with stale explicit prev_cutoff!
        t_just_before = datetime(2026, 12, 14, 23, 59, 59, 800_000, tzinfo=CN_TZ)
        _, lock_t = _hold_write_lock_for(db_path, hold_s=0.45)
        try:
            res_wait = await acquire_run(
                d_boundary,
                "code:cn_stock:607002.SH",
                "cn",
                t_just_before,
                w_far,
                1800,
                cutoff=prev_cutoff,
                db=adb,
            )
        finally:
            lock_t.join(timeout=5.0)
        assert res_wait.outcome == "expired_session"

        # 3. Acquire & build roster BEFORE rollover, then attempt publish_roster & upsert_indicators
        #    AFTER rollover with stale explicit prev_cutoff -> MUST raise ExpiredSessionError!
        acq_ok = await acquire_run(
            d_boundary,
            "code:cn_stock:607003.SH",
            "cn",
            t_before,
            w_far,
            1800,
            cutoff=prev_cutoff,
            db=adb,
        )
        assert acq_ok.outcome == "acquired" and acq_ok.run_id and acq_ok.run_token
        members = [RosterMember("cn_stock", "607003.SH", "SSE")]
        rhash = compute_roster_hash(members)
        await begin_roster(
            acq_ok.run_id, acq_ok.run_token, 1, rhash, t_before, cutoff=prev_cutoff, db=adb
        )
        await append_roster_batch(
            acq_ok.run_id, acq_ok.run_token, members, t_before, cutoff=prev_cutoff, db=adb
        )

        # Lease is still valid at t_after (only 11s after t_before), yet cutoff rolled over!
        with pytest.raises(ExpiredSessionError):
            await publish_roster(
                acq_ok.run_id, acq_ok.run_token, t_after, cutoff=prev_cutoff, db=adb
            )
        with pytest.raises(ExpiredSessionError):
            await upsert_indicators(
                acq_ok.run_id,
                acq_ok.run_token,
                [_make_row("607003.SH", session_date=d_boundary, read_at=t_before)],
                t_after,
                cutoff=prev_cutoff,
                db=adb,
            )
        with pytest.raises(ExpiredSessionError):
            await append_roster_batch(
                acq_ok.run_id,
                acq_ok.run_token,
                [RosterMember("cn_stock", "607004.SH", "SSE")],
                t_after,
                cutoff=prev_cutoff,
                db=adb,
            )
        async with adb.analytics_session() as s:
            r_row = await s.get(DailyIndicatorRun, acq_ok.run_id)
            assert r_row is not None and r_row.roster_state == "building"
            assert (
                await s.execute(select(func.count()).select_from(DailyIndicator))
            ).scalar_one() == 0
    finally:
        await adb.dispose_analytics_engine()


async def test_commit_trace_deadline_abort_and_one_slot_pool_hook_isolation(tmp_path: Path):
    """T-104 regressions:
    (a) Expiring the deadline inside SQLite's ``COMMIT`` trace callback (AFTER
        ``set_authorizer`` authorized ``COMMIT``, BEFORE ``OP_AutoCommit``) MUST
        interrupt & roll back cleanly via ``set_progress_handler(..., 1)``,
        leaving 0 rows and raising ``DbBusyError``.
    (b) In a 1-slot pool, an unrelated borrower checking out the same physical
        connection immediately after a deadline-scoped commit (even during
        ``after_transaction_end`` before ``_run_write_tx``'s ``finally`` runs!)
        or after a deadline-expired abort MUST NOT inherit any expired
        authorizer or progress handler (``PRAGMA busy_timeout`` succeeds cleanly).
    """
    from sqlalchemy.orm import Session as SyncSession

    db_path = tmp_path / "one-slot-t104.db"
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await adb.init_analytics_db() is True
    try:
        assert adb.engine is not None
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)

        # --- (a) Expire inside SQLite trace callback right before COMMIT executes ---
        cur_a = [100.0]
        trace_fired = [0]

        async with adb.analytics_session() as warm_s:
            conn = await warm_s.connection()
            drv = (await conn.get_raw_connection()).driver_connection

            def _trace_expire(sql: str) -> None:
                if sql.strip().upper() == "COMMIT":
                    trace_fired[0] += 1
                    cur_a[0] = 200.0

            await drv.set_trace_callback(_trace_expire)

        try:
            with pytest.raises(DbBusyError):
                await acquire_run(
                    SESSION_T,
                    "code:cn_stock:608001.SH",
                    "cn",
                    t0,
                    WINDOW_END_T,
                    1800,
                    cutoff=CUTOFF_OK,
                    db=adb,
                    deadline=101.0,
                    clock=lambda: cur_a[0],
                )
        finally:
            async with adb.analytics_session() as clean_s:
                conn_c = await clean_s.connection()
                drv_c = (await conn_c.get_raw_connection()).driver_connection
                await drv_c.set_trace_callback(None)

        assert trace_fired[0] == 1
        assert await _get_revision(adb) == 0
        async with adb.analytics_session() as s:
            assert (
                await s.execute(select(func.count()).select_from(DailyIndicatorRun))
            ).scalar_one() == 0
            # Unrelated borrower on the exact same 1-slot handle runs PRAGMA busy_timeout cleanly!
            assert (await s.execute(text("PRAGMA busy_timeout"))).scalar_one() == 30_000

        # --- (b) 1-slot pool reuse while yielding INSIDE after_transaction_end ---
        # Borrower A commits with an active deadline authorizer/progress_handler.
        # Inside after_transaction_end (AFTER checkin, BEFORE sess.commit() even
        # returns to _run_write_tx's finally!), clock expires AND we yield the
        # event loop via await_only so unrelated Borrower B checks out the sole
        # pooled handle and runs PRAGMA busy_timeout before A's finally executes!
        from sqlalchemy.util import await_only

        cur_b = [100.0]
        borrower_b_result: list[int] = []
        borrower_b_error: list[BaseException] = []
        after_commit_seen = [False]
        after_end_triggered = [False]

        async def _unrelated_borrower() -> None:
            try:
                async with adb.analytics_session() as sb:
                    bt = int((await sb.execute(text("PRAGMA busy_timeout"))).scalar_one())
                    borrower_b_result.append(bt)
            except BaseException as exc:  # noqa: BLE001 - captured for assertion
                borrower_b_error.append(exc)

        def _on_after_commit(_sess) -> None:
            after_commit_seen[0] = True

        def _on_after_tx_end(_sess, _tx) -> None:
            if after_commit_seen[0] and not after_end_triggered[0]:
                after_end_triggered[0] = True
                cur_b[0] = 200.0  # expire Borrower A's deadline BEFORE A's finally runs!
                await_only(_unrelated_borrower())

        event.listen(SyncSession, "after_commit", _on_after_commit)
        event.listen(SyncSession, "after_transaction_end", _on_after_tx_end)
        try:
            res_a = await acquire_run(
                SESSION_T,
                "code:cn_stock:608002.SH",
                "cn",
                t0,
                WINDOW_END_T,
                1800,
                cutoff=CUTOFF_OK,
                db=adb,
                deadline=101.0,
                clock=lambda: cur_b[0],
            )
            assert res_a.outcome == "acquired"
        finally:
            event.remove(SyncSession, "after_transaction_end", _on_after_tx_end)
            event.remove(SyncSession, "after_commit", _on_after_commit)

        assert after_commit_seen[0] is True
        assert after_end_triggered[0] is True
        assert borrower_b_error == []
        assert borrower_b_result == [30_000]
    finally:
        await adb.dispose_analytics_engine()


async def test_two_slot_pool_concurrent_checkin_overlap_never_mutates_listeners(
    tmp_path: Path, monkeypatch
):
    """T-106 regression: in a 2-slot pool, forcing Task 1 to yield inside
    SQLAlchemy's ``checkin`` cleanup while Task 2 runs a full deadline-scoped
    ``_run_write_tx`` MUST NOT raise ``RuntimeError: deque mutated during iteration``,
    must commit both rows cleanly, and must preserve full 2-slot pool capacity."""
    import app.core.analytics_db as adb_mod

    db_path = tmp_path / "two-slot-t106.db"
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=2,
        max_overflow=0,
    )
    assert await adb.init_analytics_db() is True
    try:
        assert adb.engine is not None
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)

        initial_checkin_len = len(adb.engine.sync_engine.pool.dispatch.checkin)
        initial_commit_len = len(adb.engine.sync_engine.dispatch.commit)

        t1_in_checkin = asyncio.Event()
        release_t1 = asyncio.Event()
        t1_committing = [False]
        paused_once = [False]
        orig_clear = adb_mod._clear_sqlite_hooks_dbapi

        def _mark_commit(_conn):
            t1_committing[0] = True

        def _pausing_clear(dbapi_connection):
            orig_clear(dbapi_connection)
            # Pause specifically inside Task 1's commit pool checkin (mid-dispatch iteration!).
            if t1_committing[0] and not paused_once[0]:
                paused_once[0] = True
                t1_in_checkin.set()
                dbapi_connection.await_(release_t1.wait())

        # Warm the pool with 1 connection first, then install the pausing checkin hook.
        async with adb.analytics_session() as warm:
            await warm.execute(text("SELECT 1"))

        event.listen(adb.engine.sync_engine, "commit", _mark_commit)
        monkeypatch.setattr(adb_mod, "_clear_sqlite_hooks_dbapi", _pausing_clear)
        try:
            task1 = asyncio.create_task(
                acquire_run(
                    SESSION_T,
                    "code:cn_stock:609001.SH",
                    "cn",
                    t0,
                    WINDOW_END_T,
                    1800,
                    cutoff=CUTOFF_OK,
                    db=adb,
                    deadline=time.monotonic() + 10.0,
                )
            )
            await asyncio.wait_for(t1_in_checkin.wait(), timeout=5.0)

            # While Task 1 is suspended INSIDE SQLAlchemy's checkin listener iteration,
            # Task 2 executes a full deadline-scoped write on slot 2!
            res2 = await acquire_run(
                SESSION_T,
                "code:cn_stock:609002.SH",
                "cn",
                t0,
                WINDOW_END_T,
                1800,
                cutoff=CUTOFF_OK,
                db=adb,
                deadline=time.monotonic() + 10.0,
            )
            assert res2.outcome == "acquired"
            assert len(adb.engine.sync_engine.pool.dispatch.checkin) == initial_checkin_len
            assert len(adb.engine.sync_engine.dispatch.commit) == initial_commit_len + 1

            release_t1.set()
            res1 = await asyncio.wait_for(task1, timeout=5.0)
            assert res1.outcome == "acquired"
        finally:
            release_t1.set()
            monkeypatch.undo()
            event.remove(adb.engine.sync_engine, "commit", _mark_commit)

        # Both rows durably committed, 0 leaked checkouts, and both pool slots immediately usable!
        assert adb.engine.sync_engine.pool.checkedout() == 0
        async with adb.analytics_session() as s1, adb.analytics_session() as s2:
            c1 = (await s1.execute(select(func.count()).select_from(DailyIndicatorRun))).scalar_one()
            c2 = (await s2.execute(text("PRAGMA busy_timeout"))).scalar_one()
            assert c1 == 2 and c2 == 30_000
    finally:
        await adb.dispose_analytics_engine()


async def test_cancel_during_on_checkin_native_hook_cleanup_never_strands_pool_slot(
    tmp_path: Path, monkeypatch
):
    """T-108 Issue 1 regression: cancelling a caller while ``_on_checkin`` awaits
    native SQLite hook cleanup on the worker thread MUST propagate ``CancelledError``
    WITHOUT stranding the sole pool slot (``pool.checkedout() == 0``, next checkout
    and write succeed cleanly)."""
    import app.core.analytics_db as adb_mod

    db_path = tmp_path / "cancel-checkin-t108.db"
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await adb.init_analytics_db() is True
    worker_paused = threading.Event()
    resume_worker = threading.Event()
    try:
        assert adb.engine is not None
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)

        # Warm the single pooled connection and capture its underlying aiosqlite worker.
        async with adb.analytics_session() as warm:
            await warm.execute(text("SELECT 1"))

        commit_seen = [False]
        paused_once = [False]

        def _on_commit_probe(_conn):
            commit_seen[0] = True

        orig_clear = adb_mod._clear_sqlite_hooks_dbapi

        def _blocking_clear(dbapi_connection):
            raw_aio = getattr(dbapi_connection, "_connection", None)
            raw_sqlite = getattr(raw_aio, "_conn", None) if raw_aio is not None else None
            if (
                commit_seen[0]
                and not paused_once[0]
                and raw_aio is not None
                and raw_sqlite is not None
            ):
                paused_once[0] = True

                def _paused_reset():
                    worker_paused.set()
                    resume_worker.wait(timeout=10.0)
                    raw_sqlite.set_progress_handler(None, 0)
                    raw_sqlite.set_authorizer(None)

                dbapi_connection.await_(raw_aio._execute(_paused_reset))
                return
            orig_clear(dbapi_connection)

        event.listen(adb.engine.sync_engine, "commit", _on_commit_probe)
        monkeypatch.setattr(adb_mod, "_clear_sqlite_hooks_dbapi", _blocking_clear)
        try:
            task = asyncio.create_task(
                acquire_run(
                    SESSION_T,
                    "code:cn_stock:609101.SH",
                    "cn",
                    t0,
                    WINDOW_END_T,
                    1800,
                    cutoff=CUTOFF_OK,
                    db=adb,
                    deadline=time.monotonic() + 10.0,
                )
            )
            for _ in range(200):
                if worker_paused.is_set():
                    break
                await asyncio.sleep(0.01)
            assert worker_paused.is_set()

            # Cancel while _on_checkin is awaiting the paused SQLite worker!
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            monkeypatch.undo()
            event.remove(adb.engine.sync_engine, "commit", _on_commit_probe)

        # Sole pool slot MUST be released immediately (checkedout == 0) even BEFORE worker resumes!
        assert adb.active_session_count == 0
        assert adb.engine.sync_engine.pool.checkedout() == 0

        # Next borrower on the 1-slot pool checks out and writes cleanly!
        res2 = await acquire_run(
            SESSION_T,
            "code:cn_stock:609102.SH",
            "cn",
            t0,
            WINDOW_END_T,
            1800,
            cutoff=CUTOFF_OK,
            db=adb,
            deadline=time.monotonic() + 5.0,
        )
        assert res2.outcome == "acquired"
        async with adb.analytics_session() as s:
            cnt = (
                await s.execute(select(func.count()).select_from(DailyIndicatorRun))
            ).scalar_one()
            bt = (await s.execute(text("PRAGMA busy_timeout"))).scalar_one()
            assert cnt == 2 and bt == 30_000
    finally:
        resume_worker.set()
        assert await adb.dispose_analytics_engine(drain_timeout_s=2.0) is True


async def test_cancel_blocked_in_begin_immediate_preserves_cancelled_error_not_pending_rollback(
    tmp_path: Path,
):
    """T-108 Issue 2 regression: cancelling a deadline-scoped writer blocked at
    ``BEGIN IMMEDIATE`` invalidates its SQLAlchemy ``Connection``; cleanup MUST
    preserve the original ``asyncio.CancelledError`` (never raising
    ``PendingRollbackError``) and leave the 1-slot pool clean for the next write."""
    db_path = tmp_path / "cancel-begin-t108.db"
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await adb.init_analytics_db() is True
    blocker = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        assert adb.engine is not None
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)

        # Hold a real SQLite write lock so acquire_run blocks inside BEGIN IMMEDIATE.
        blocker.execute("BEGIN IMMEDIATE")
        entered_begin = asyncio.Event()

        def _on_exec(_conn, _cur, stmt, _params, _ctx, _em):
            if stmt.strip().upper() == "BEGIN IMMEDIATE":
                entered_begin.set()

        event.listen(adb.engine.sync_engine, "before_cursor_execute", _on_exec)
        try:
            task = asyncio.create_task(
                acquire_run(
                    SESSION_T,
                    "code:cn_stock:609201.SH",
                    "cn",
                    t0,
                    WINDOW_END_T,
                    1800,
                    cutoff=CUTOFF_OK,
                    db=adb,
                    deadline=time.monotonic() + 1.0,
                )
            )
            await asyncio.wait_for(entered_begin.wait(), timeout=5.0)
            await asyncio.sleep(0.05)  # ensure SQLite busy_timeout wait is in flight

            task.cancel()
            try:
                await task
                pytest.fail("expected asyncio.CancelledError")
            except asyncio.CancelledError:
                pass  # MUST be CancelledError, NEVER PendingRollbackError!
        finally:
            event.remove(adb.engine.sync_engine, "before_cursor_execute", _on_exec)
            if blocker.in_transaction:
                blocker.execute("ROLLBACK")

        # Wait briefly for any aborted-session cleanup task to finish releasing the slot.
        for _ in range(100):
            if adb.active_session_count == 0 and adb.engine.sync_engine.pool.checkedout() == 0:
                break
            await asyncio.sleep(0.01)
        assert adb.active_session_count == 0
        assert adb.engine.sync_engine.pool.checkedout() == 0

        # Subsequent write on the exact same 1-slot pool succeeds cleanly!
        res = await acquire_run(
            SESSION_T,
            "code:cn_stock:609202.SH",
            "cn",
            t0,
            WINDOW_END_T,
            1800,
            cutoff=CUTOFF_OK,
            db=adb,
            deadline=time.monotonic() + 5.0,
        )
        assert res.outcome == "acquired"
        async with adb.analytics_session() as s:
            assert (await s.execute(text("PRAGMA busy_timeout"))).scalar_one() == 30_000
    finally:
        if blocker.in_transaction:
            blocker.execute("ROLLBACK")
        blocker.close()
        assert await adb.dispose_analytics_engine(drain_timeout_s=2.0) is True


async def test_dispose_returns_false_while_detached_dbapi_still_open_then_true_after_close(
    tmp_path: Path, monkeypatch
):
    """T-110 Issue 1 regression: when ``dispose_analytics_engine()`` times out while
    a detached DBAPI worker from a cancelled ``_on_checkin`` is still alive, it MUST
    return ``False`` (never falsely ``True``), keep driving ``raw_aio.close()``, and
    return ``True`` only once the handle and worker thread actually close."""
    import app.core.analytics_db as adb_mod

    db_path = tmp_path / "dispose-detached-t110.db"
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await adb.init_analytics_db() is True
    worker_paused = threading.Event()
    resume_worker = threading.Event()
    detached_aio: list[object] = []
    try:
        assert adb.engine is not None
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)

        async with adb.analytics_session() as warm:
            await warm.execute(text("SELECT 1"))

        commit_seen = [False]
        paused_once = [False]

        def _on_commit_probe(_conn):
            commit_seen[0] = True

        orig_clear = adb_mod._clear_sqlite_hooks_dbapi

        def _blocking_clear(dbapi_connection):
            raw_aio = getattr(dbapi_connection, "_connection", None)
            raw_sqlite = getattr(raw_aio, "_conn", None) if raw_aio is not None else None
            if (
                commit_seen[0]
                and not paused_once[0]
                and raw_aio is not None
                and raw_sqlite is not None
            ):
                paused_once[0] = True
                detached_aio.append(raw_aio)

                def _paused_reset():
                    worker_paused.set()
                    resume_worker.wait(timeout=10.0)
                    raw_sqlite.set_progress_handler(None, 0)
                    raw_sqlite.set_authorizer(None)

                dbapi_connection.await_(raw_aio._execute(_paused_reset))
                return
            orig_clear(dbapi_connection)

        event.listen(adb.engine.sync_engine, "commit", _on_commit_probe)
        monkeypatch.setattr(adb_mod, "_clear_sqlite_hooks_dbapi", _blocking_clear)
        try:
            task = asyncio.create_task(
                acquire_run(
                    SESSION_T,
                    "code:cn_stock:609301.SH",
                    "cn",
                    t0,
                    WINDOW_END_T,
                    1800,
                    cutoff=CUTOFF_OK,
                    db=adb,
                    deadline=time.monotonic() + 10.0,
                )
            )
            for _ in range(200):
                if worker_paused.is_set():
                    break
                await asyncio.sleep(0.01)
            assert worker_paused.is_set()

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            monkeypatch.undo()
            event.remove(adb.engine.sync_engine, "commit", _on_commit_probe)

        assert len(detached_aio) == 1
        raw_aio = detached_aio[0]
        assert adb.active_session_count == 0
        assert adb.engine.sync_engine.pool.checkedout() == 0

        # While detached worker is still paused, dispose MUST return False (never True!).
        disposed_early = await adb.dispose_analytics_engine(
            drain_timeout_s=0.05, cancel_wait_s=0.05
        )
        assert disposed_early is False
        assert raw_aio._thread.is_alive() is True  # type: ignore[attr-defined]
        assert len(adb._unclosed_aborted_dbapis) == 1

        # Once worker resumes, close() finishes automatically and dispose returns True!
        resume_worker.set()
        disposed_final = await adb.dispose_analytics_engine(
            drain_timeout_s=2.0, cancel_wait_s=1.0
        )
        assert disposed_final is True
        assert raw_aio._thread.is_alive() is False  # type: ignore[attr-defined]
        assert raw_aio._connection is None  # type: ignore[attr-defined]
        with pytest.raises(ValueError, match="no active connection"):
            await raw_aio.execute("SELECT 1")  # type: ignore[attr-defined]
    finally:
        resume_worker.set()
        await adb.dispose_analytics_engine(drain_timeout_s=2.0)


async def test_cancel_during_session_close_on_checkin_never_corrupts_replacement_borrower(
    tmp_path: Path, monkeypatch
):
    """T-110 Issue 2 regression: cancelling inside ``session.close()`` -> ``_on_checkin``
    on a 1-slot pool MUST let SQLAlchemy finish native proxy finalization so the old
    proxy is unlinked from ``connection_record`` and NEVER invalidates a replacement
    borrower's connection or corrupts ``pool.checkedout()``."""
    import app.core.analytics_db as adb_mod

    db_path = tmp_path / "cancel-session-close-t110.db"
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await adb.init_analytics_db() is True
    worker_paused = threading.Event()
    resume_worker = threading.Event()
    try:
        assert adb.engine is not None
        pool = adb.engine.sync_engine.pool

        # Warm the sole pool slot first.
        async with adb.analytics_session() as warm:
            await warm.execute(text("SELECT 1"))

        entering_close = [False]
        paused_once = [False]
        orig_clear = adb_mod._clear_sqlite_hooks_dbapi

        def _blocking_clear_on_close(dbapi_connection):
            raw_aio = getattr(dbapi_connection, "_connection", None)
            raw_sqlite = getattr(raw_aio, "_conn", None) if raw_aio is not None else None
            if (
                entering_close[0]
                and not paused_once[0]
                and raw_aio is not None
                and raw_sqlite is not None
            ):
                paused_once[0] = True

                def _paused_reset():
                    worker_paused.set()
                    resume_worker.wait(timeout=10.0)
                    raw_sqlite.set_progress_handler(None, 0)
                    raw_sqlite.set_authorizer(None)

                dbapi_connection.await_(raw_aio._execute(_paused_reset))
                return
            orig_clear(dbapi_connection)

        monkeypatch.setattr(adb_mod, "_clear_sqlite_hooks_dbapi", _blocking_clear_on_close)

        async def _borrower_a() -> None:
            async with adb.analytics_session() as sa:
                await sa.execute(text("BEGIN IMMEDIATE"))
                await sa.execute(
                    text("INSERT INTO analytics_meta (key, value) VALUES ('uncommitted_a', 1)")
                )
                entering_close[0] = True
                # Exiting async with triggers session.close() -> rollback -> _on_checkin!

        try:
            task_a = asyncio.create_task(_borrower_a())
            for _ in range(200):
                if worker_paused.is_set():
                    break
                await asyncio.sleep(0.01)
            assert worker_paused.is_set()

            task_a.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task_a
        finally:
            monkeypatch.undo()

        # Proxy finalized cleanly: 0 active sessions, 0 checked out!
        assert adb.active_session_count == 0
        assert pool.checkedout() == 0

        # Replacement borrower B checks out the sole slot, holds checkedout()==1,
        # survives A's detached worker resuming & closing, and commits cleanly!
        async with adb.analytics_session() as sb:
            await sb.execute(text("BEGIN IMMEDIATE"))
            assert pool.checkedout() == 1
            await sb.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('from_b', 99)")
            )
            # Resume A's detached worker while B is active and let A's cleanup finish!
            resume_worker.set()
            await asyncio.sleep(0.05)
            # B's connection MUST remain valid and pool.checkedout() MUST still be 1!
            assert pool.checkedout() == 1
            val_b = (
                await sb.execute(
                    text("SELECT value FROM analytics_meta WHERE key = 'from_b'")
                )
            ).scalar_one()
            assert val_b == 99
            await sb.commit()

        assert pool.checkedout() == 0
        async with adb.analytics_session() as verify_s:
            rows = dict(
                (await verify_s.execute(text("SELECT key, value FROM analytics_meta"))).all()
            )
            assert rows.get("from_b") == 99
            assert "uncommitted_a" not in rows
    finally:
        resume_worker.set()
        assert await adb.dispose_analytics_engine(drain_timeout_s=2.0) is True


async def test_cancel_during_busy_rollback_checkin_never_retries_attempt_2(
    tmp_path: Path, monkeypatch
):
    """T-112 Issue 1a regression: a real SQLite BUSY on attempt 1 followed by
    cancellation during rollback ``_on_checkin`` MUST raise ``CancelledError``
    immediately and MUST NOT proceed to attempt 2 or commit any row."""
    import app.core.analytics_db as adb_mod
    import app.crud.daily_indicator as di_mod

    db_path = tmp_path / "busy-rollback-cancel-t112.db"
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await adb.init_analytics_db() is True
    blocker = sqlite3.connect(str(db_path), isolation_level=None)
    worker_paused = threading.Event()
    resume_worker = threading.Event()
    try:
        assert adb.engine is not None
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)

        # Warm the pool handle first.
        async with adb.analytics_session() as warm:
            await warm.execute(text("SELECT 1"))

        begin_attempts = [0]
        hit_busy = [False]
        paused_once = [False]

        def _count_begin(_conn, _cur, stmt, _params, _ctx, _em):
            if stmt.strip().upper() == "BEGIN IMMEDIATE":
                begin_attempts[0] += 1

        orig_set_bt = di_mod.set_busy_timeout

        async def _short_bt(conn, dl, **kwargs):
            # Cap attempt 1 busy_timeout to 50 ms so real SQLite returns SQLITE_BUSY
            # while ample operation deadline (~9.9 s) remains for retry!
            if begin_attempts[0] == 0:
                kwargs["cap_ms"] = 50
            return await orig_set_bt(conn, dl, **kwargs)

        orig_clear = adb_mod._clear_sqlite_hooks_dbapi

        def _pause_on_busy_rollback(dbapi_connection):
            raw_aio = getattr(dbapi_connection, "_connection", None)
            raw_sqlite = getattr(raw_aio, "_conn", None) if raw_aio is not None else None
            if (
                begin_attempts[0] >= 1
                and not paused_once[0]
                and raw_aio is not None
                and raw_sqlite is not None
            ):
                paused_once[0] = True
                hit_busy[0] = True

                def _paused_reset():
                    worker_paused.set()
                    resume_worker.wait(timeout=10.0)
                    raw_sqlite.set_progress_handler(None, 0)
                    raw_sqlite.set_authorizer(None)

                dbapi_connection.await_(raw_aio._execute(_paused_reset))
                return
            orig_clear(dbapi_connection)

        # Hold a real SQLite write lock so attempt 1 genuinely fails with SQLITE_BUSY.
        blocker.execute("BEGIN IMMEDIATE")
        event.listen(adb.engine.sync_engine, "before_cursor_execute", _count_begin)
        monkeypatch.setattr(di_mod, "set_busy_timeout", _short_bt)
        monkeypatch.setattr(adb_mod, "_clear_sqlite_hooks_dbapi", _pause_on_busy_rollback)
        try:
            task = asyncio.create_task(
                acquire_run(
                    SESSION_T,
                    "code:cn_stock:609401.SH",
                    "cn",
                    t0,
                    WINDOW_END_T,
                    1800,
                    cutoff=CUTOFF_OK,
                    db=adb,
                    deadline=time.monotonic() + 10.0,
                )
            )
            for _ in range(200):
                if worker_paused.is_set():
                    break
                await asyncio.sleep(0.01)
            assert worker_paused.is_set()

            # Release blocker right before cancelling so attempt 2 WOULD succeed if retried!
            blocker.execute("ROLLBACK")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            monkeypatch.undo()
            event.remove(adb.engine.sync_engine, "before_cursor_execute", _count_begin)
            if blocker.in_transaction:
                blocker.execute("ROLLBACK")

        assert hit_busy[0] is True
        assert begin_attempts[0] == 1  # Attempt 2 MUST NOT execute!
        async with adb.analytics_session() as verify_s:
            assert (
                await verify_s.execute(select(func.count()).select_from(DailyIndicatorRun))
            ).scalar_one() == 0
    finally:
        resume_worker.set()
        if blocker.in_transaction:
            blocker.execute("ROLLBACK")
        blocker.close()
        assert await adb.dispose_analytics_engine(drain_timeout_s=2.0) is True


@pytest.mark.parametrize("op", ["commit", "rollback"])
async def test_direct_managed_session_commit_and_rollback_surface_checkin_cancel_immediately(
    tmp_path: Path, monkeypatch, op: str
):
    """T-112 Issue 1b regression: direct ``await sess.commit()`` and ``await sess.rollback()``
    inside ``async with adb.analytics_session()`` MUST raise ``CancelledError`` immediately
    when ``_on_checkin`` was cancelled, without executing subsequent body statements."""
    import app.core.analytics_db as adb_mod

    db_path = tmp_path / f"direct-{op}-cancel-t112.db"
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await adb.init_analytics_db() is True
    worker_paused = threading.Event()
    resume_worker = threading.Event()
    try:
        async with adb.analytics_session() as warm:
            await warm.execute(text("SELECT 1"))

        armed = [False]
        paused_once = [False]
        continued_after_op = [False]
        orig_clear = adb_mod._clear_sqlite_hooks_dbapi

        def _pause_clear(dbapi_connection):
            raw_aio = getattr(dbapi_connection, "_connection", None)
            raw_sqlite = getattr(raw_aio, "_conn", None) if raw_aio is not None else None
            if armed[0] and not paused_once[0] and raw_aio is not None and raw_sqlite is not None:
                paused_once[0] = True

                def _paused_reset():
                    worker_paused.set()
                    resume_worker.wait(timeout=10.0)
                    raw_sqlite.set_progress_handler(None, 0)
                    raw_sqlite.set_authorizer(None)

                dbapi_connection.await_(raw_aio._execute(_paused_reset))
                return
            orig_clear(dbapi_connection)

        monkeypatch.setattr(adb_mod, "_clear_sqlite_hooks_dbapi", _pause_clear)

        async def _caller() -> None:
            async with adb.analytics_session() as sess:
                await sess.execute(text("BEGIN IMMEDIATE"))
                await sess.execute(
                    text("INSERT INTO analytics_meta (key, value) VALUES ('direct_op', 1)")
                )
                armed[0] = True
                if op == "commit":
                    await sess.commit()
                else:
                    await sess.rollback()
                # MUST NEVER REACH HERE!
                continued_after_op[0] = True

        try:
            task = asyncio.create_task(_caller())
            for _ in range(200):
                if worker_paused.is_set():
                    break
                await asyncio.sleep(0.01)
            assert worker_paused.is_set()

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            monkeypatch.undo()

        assert continued_after_op[0] is False
        assert adb.active_session_count == 0
        assert adb.engine is not None and adb.engine.sync_engine.pool.checkedout() == 0
    finally:
        resume_worker.set()
        assert await adb.dispose_analytics_engine(drain_timeout_s=2.0) is True


async def test_detached_dbapi_close_failure_keeps_dispose_returning_false(
    tmp_path: Path, monkeypatch
):
    """T-112 Issue 2 regression: when an injected error aborts ``raw_aio.close()``
    before native ``sqlite3.Connection.close()`` executes (leaving the native handle
    still open/queryable even though aiosqlite cleared ``_connection`` and stopped its
    worker), ``dispose_analytics_engine()`` MUST return ``False`` (never ``True``)."""
    import app.core.analytics_db as adb_mod

    db_path = tmp_path / "detached-close-fail-t112.db"
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await adb.init_analytics_db() is True
    worker_paused = threading.Event()
    resume_worker = threading.Event()
    leaked_native_conns: list[sqlite3.Connection] = []
    try:
        assert adb.engine is not None
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)

        async with adb.analytics_session() as warm:
            await warm.execute(text("SELECT 1"))

        commit_seen = [False]
        paused_once = [False]

        def _on_commit_probe(_conn):
            commit_seen[0] = True

        orig_clear = adb_mod._clear_sqlite_hooks_dbapi

        def _pause_and_poison_close(dbapi_connection):
            raw_aio = getattr(dbapi_connection, "_connection", None)
            raw_sqlite = getattr(raw_aio, "_conn", None) if raw_aio is not None else None
            if (
                commit_seen[0]
                and not paused_once[0]
                and raw_aio is not None
                and raw_sqlite is not None
            ):
                paused_once[0] = True
                leaked_native_conns.append(raw_sqlite)
                # Inject a failure right before native sqlite3.Connection.close() runs.
                orig_exec = raw_aio._execute

                async def _failing_close_exec(fn, *args, **kwargs):
                    if fn == raw_sqlite.close:
                        raise RuntimeError("injected worker close failure")
                    return await orig_exec(fn, *args, **kwargs)

                raw_aio._execute = _failing_close_exec  # type: ignore[method-assign]

                def _paused_reset():
                    worker_paused.set()
                    resume_worker.wait(timeout=10.0)
                    raw_sqlite.set_progress_handler(None, 0)
                    raw_sqlite.set_authorizer(None)

                dbapi_connection.await_(orig_exec(_paused_reset))
                return
            orig_clear(dbapi_connection)

        event.listen(adb.engine.sync_engine, "commit", _on_commit_probe)
        monkeypatch.setattr(adb_mod, "_clear_sqlite_hooks_dbapi", _pause_and_poison_close)
        try:
            task = asyncio.create_task(
                acquire_run(
                    SESSION_T,
                    "code:cn_stock:609501.SH",
                    "cn",
                    t0,
                    WINDOW_END_T,
                    1800,
                    cutoff=CUTOFF_OK,
                    db=adb,
                    deadline=time.monotonic() + 10.0,
                )
            )
            for _ in range(200):
                if worker_paused.is_set():
                    break
                await asyncio.sleep(0.01)
            assert worker_paused.is_set()

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            monkeypatch.undo()
            event.remove(adb.engine.sync_engine, "commit", _on_commit_probe)

        assert len(leaked_native_conns) == 1
        # Resume worker -> _close_aborted_dbapi runs raw_aio.close(), which FAILS before
        # native sqlite3.Connection.close() while aiosqlite clears _connection & stops thread!
        resume_worker.set()
        for _ in range(100):
            if not adb._aborted_dbapi_tasks:
                break
            await asyncio.sleep(0.01)

        # Native sqlite3 handle was genuinely NOT closed (check_same_thread avoided via
        # verifying failed tracking + dispose returning False on repeated calls!).
        assert len(adb._failed_aborted_dbapis) == 1
        assert len(adb._unclosed_aborted_dbapis) == 1
        assert await adb.dispose_analytics_engine(drain_timeout_s=0.2, cancel_wait_s=0.1) is False
        assert await adb.dispose_analytics_engine(drain_timeout_s=0.1, cancel_wait_s=0.1) is False
    finally:
        resume_worker.set()
        # Note: leaked_native_conns[0] was created on aiosqlite's worker thread; SQLite's
        # C close runs cleanly on GC/exit, and dispose returned False as required.
        leaked_native_conns.clear()


async def test_cancelled_detached_close_masking_worker_error_keeps_dispose_false(
    tmp_path: Path, monkeypatch
):
    """T-114 regression: cancelling the detached ``_close_aborted_dbapi`` task while
    ``raw_aio.close()`` is queued/running (masking a worker-side ``sqlite3.OperationalError``
    before native ``sqlite3.Connection.close()``, while aiosqlite clears ``_connection`` and
    stops its worker) MUST record the handle in ``_failed_aborted_dbapis`` so both immediate
    and repeated ``dispose_analytics_engine()`` calls return ``False`` (never ``True``)."""
    import app.core.analytics_db as adb_mod

    db_path = tmp_path / "cancel-detached-close-t114.db"
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
        pool_size=1,
        max_overflow=0,
    )
    assert await adb.init_analytics_db() is True
    worker_paused = threading.Event()
    resume_worker = threading.Event()
    close_queued = asyncio.Event()
    detached_aio: list[object] = []
    retained_native: list[sqlite3.Connection] = []
    try:
        assert adb.engine is not None
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)

        async with adb.analytics_session() as warm:
            await warm.execute(text("SELECT 1"))

        commit_seen = [False]
        paused_once = [False]

        def _on_commit_probe(_conn):
            commit_seen[0] = True

        orig_clear = adb_mod._clear_sqlite_hooks_dbapi

        def _pause_and_poison_worker_close(dbapi_connection):
            raw_aio = getattr(dbapi_connection, "_connection", None)
            raw_sqlite = getattr(raw_aio, "_conn", None) if raw_aio is not None else None
            if (
                commit_seen[0]
                and not paused_once[0]
                and raw_aio is not None
                and raw_sqlite is not None
            ):
                paused_once[0] = True
                detached_aio.append(raw_aio)
                retained_native.append(raw_sqlite)
                orig_exec = raw_aio._execute

                async def _failing_worker_close(fn, *args, **kwargs):
                    if fn == raw_sqlite.close:
                        close_queued.set()

                        def _fail_before_close():
                            raise sqlite3.OperationalError("injected worker close failure")

                        return await orig_exec(_fail_before_close)
                    return await orig_exec(fn, *args, **kwargs)

                raw_aio._execute = _failing_worker_close  # type: ignore[method-assign]

                def _paused_reset():
                    worker_paused.set()
                    resume_worker.wait(timeout=10.0)
                    raw_sqlite.set_progress_handler(None, 0)
                    raw_sqlite.set_authorizer(None)

                dbapi_connection.await_(orig_exec(_paused_reset))
                return
            orig_clear(dbapi_connection)

        event.listen(adb.engine.sync_engine, "commit", _on_commit_probe)
        monkeypatch.setattr(
            adb_mod, "_clear_sqlite_hooks_dbapi", _pause_and_poison_worker_close
        )
        try:
            task = asyncio.create_task(
                acquire_run(
                    SESSION_T,
                    "code:cn_stock:609601.SH",
                    "cn",
                    t0,
                    WINDOW_END_T,
                    1800,
                    cutoff=CUTOFF_OK,
                    db=adb,
                    deadline=time.monotonic() + 10.0,
                )
            )
            for _ in range(200):
                if worker_paused.is_set():
                    break
                await asyncio.sleep(0.01)
            assert worker_paused.is_set()

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            monkeypatch.undo()
            event.remove(adb.engine.sync_engine, "commit", _on_commit_probe)

        # Wait until _close_aborted_dbapi has queued raw_aio.close(), then cancel it
        # externally AND resume the worker so aiosqlite clears _connection & stops _thread
        # while the worker raises sqlite3.OperationalError before native close()!
        await asyncio.wait_for(close_queued.wait(), timeout=5.0)
        close_tasks = list(adb._aborted_dbapi_tasks.values())
        assert len(close_tasks) == 1
        close_tasks[0].cancel()
        resume_worker.set()
        with pytest.raises(asyncio.CancelledError):
            await close_tasks[0]

        # Wait for aiosqlite's worker thread to stop after clearing _connection.
        raw_aio = detached_aio[0]
        for _ in range(100):
            if not raw_aio._thread.is_alive():  # type: ignore[attr-defined]
                break
            await asyncio.sleep(0.01)
        assert raw_aio._connection is None  # type: ignore[attr-defined]
        assert raw_aio._thread.is_alive() is False  # type: ignore[attr-defined]

        # Even though aiosqlite cleared _connection and stopped its worker, the handle
        # MUST remain in _failed_aborted_dbapis and dispose MUST return False repeatedly!
        assert len(adb._failed_aborted_dbapis) == 1
        assert len(adb._unclosed_aborted_dbapis) == 1
        assert await adb.dispose_analytics_engine(drain_timeout_s=0.2, cancel_wait_s=0.1) is False
        assert await adb.dispose_analytics_engine(drain_timeout_s=0.1, cancel_wait_s=0.1) is False
    finally:
        resume_worker.set()
        retained_native.clear()
