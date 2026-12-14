"""Comprehensive tests for Task 2.3 read/query functions and Task 2.4 retention
pruning (``app/crud/daily_indicator_queries.py`` & ``daily_indicator_maintenance.py``).
"""

from __future__ import annotations

import math
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, func, select, text, update

from app.core.analytics_db import AnalyticsDatabase
from app.core.auth import Principal
from app.core.security import READ_SCOPE, WRITE_SCOPE
from app.crud.daily_indicator import (
    MAX_BIND_PARAMS,
    AnalyticsForbiddenError,
    CursorInvalidError,
    CursorMismatchError,
    RosterMember,
    SnapshotChangedError,
    acquire_run,
    append_roster_batch,
    begin_roster,
    compute_roster_hash,
    counts_for_roster,
    expire_stale_runs,
    finish_run,
    history,
    is_analytics_admin,
    latest_covered_date,
    list_runs,
    prior_exchange_counts,
    prune_expired,
    publish_roster,
    record_non_session,
    refresh_settled_covered,
    retry_candidates,
    roster_anchor,
    roster_counts,
    skip_set,
    snapshot_page,
    upsert_indicators,
)
from app.crud.daily_indicator_queries import _LATEST_FALLBACK_SQL
from app.models.analytics import (
    AnalyticsMeta,
    DailyIndicator,
    DailyIndicatorDayStats,
    DailyIndicatorRetryIntent,
    DailyIndicatorRun,
    DailyIndicatorRunMember,
    DailyIndicatorSettledCovered,
)
from app.services.indicators_snapshot import (
    CALC_VERSION,
    ComputedIndicatorRow,
)
from scripts.indicator_roster_override import create_roster_override

CN_TZ = ZoneInfo("Asia/Shanghai")
SESSION_T = date(2026, 12, 14)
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


def _make_principal(username: str, subject_id: str | None, scope: str = WRITE_SCOPE) -> Principal:
    user = SimpleNamespace(username=username, subject_id=subject_id)
    return Principal(user=user, scope=scope)  # type: ignore[arg-type]


def _make_row(
    code: str,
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
    close: float | None = 10.0,
    amount_20d_med: float | None = 1e8,
    slope20: float | None = 0.1,
    slope26: float | None = 0.2,
    eff25: float | None = 0.3,
    rsrs_z40: float | None = 0.4,
    rsrs_z120: float | None = 0.5,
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


async def _publish_roster(
    adb: AnalyticsDatabase,
    run_id: int,
    run_token: str,
    members: list[RosterMember],
    now: datetime,
    *,
    cutoff: date = CUTOFF_OK,
    owner_subject: str | None = None,
    group_uuid: str | None = None,
    anchor_cas=None,
) -> None:
    rhash = compute_roster_hash(members)
    await begin_roster(run_id, run_token, len(members), rhash, now, cutoff=cutoff, db=adb)
    await append_roster_batch(run_id, run_token, members, now, cutoff=cutoff, db=adb)
    await publish_roster(
        run_id,
        run_token,
        now,
        cutoff=cutoff,
        owner_subject=owner_subject,
        group_uuid=group_uuid,
        anchor_cas=anchor_cas,
        db=adb,
    )


# ---- 1. skip_set, roster_counts, counts_for_roster --------------------------


async def test_skip_set_criteria_and_900_bind_param_batching(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    try:
        t_pre = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)
        t_rec = datetime(2026, 12, 14, 15, 55, 0, tzinfo=CN_TZ)
        t_ver = datetime(2026, 12, 14, 18, 5, 0, tzinfo=CN_TZ)

        acq = await acquire_run(
            SESSION_T, "scope:cn_stock:catalogue", "cn", t_pre, WINDOW_END_T, 7200, cutoff=CUTOFF_OK, db=adb
        )
        assert acq.run_id and acq.run_token and adb.engine is not None

        # Seed rows covering every skip_set boundary condition + 1,050 verified rows (> 900 binds).
        rows = [
            _make_row("600001.SH", read_at=t_ver),  # verified, complete, ungapped -> SKIP
            _make_row("600002.SH", read_at=t_ver, gapped=True),  # gapped -> NOT skipped
            _make_row("600003.SH", read_at=t_ver, rsrs_z120=None),  # missing indicator -> NOT skipped
            _make_row("600004.SH", is_fresh=False, last_bar_date=date(2026, 12, 11)),  # stale -> NOT skipped
            _make_row("600005.SH", read_at=t_pre),  # provisional (0) -> NOT skipped
            _make_row("600006.SH", read_at=t_pre),  # will become reconciled (1) -> NOT skipped!
            _make_row("600007.SH", read_at=t_ver, calc_version=1),  # old version when checking v2 -> NOT skipped
            *[_make_row(f"{610000 + i:06d}.SH", read_at=t_ver) for i in range(1050)],
        ]
        await upsert_indicators(acq.run_id, acq.run_token, rows, t_pre, cutoff=CUTOFF_OK, db=adb)
        # Reconcile 600006.SH to finality=1 (< 18:00).
        await upsert_indicators(
            acq.run_id, acq.run_token, [_make_row("600006.SH", read_at=t_rec)], t_pre, cutoff=CUTOFF_OK, db=adb
        )

        max_binds = [0]

        @event.listens_for(adb.engine.sync_engine, "before_cursor_execute")
        def _spy(_conn, _cur, _stmt, params, _ctx, _em):
            if isinstance(params, (tuple, list, dict)):
                max_binds[0] = max(max_binds[0], len(params))

        all_members = [("cn_stock", r.code) for r in rows] + [("cn_stock", "699999.SH")]
        skipped = await skip_set(SESSION_T, all_members, calc_version=1, db=adb)
        assert max_binds[0] <= MAX_BIND_PARAMS
        assert ("cn_stock", "600001.SH") in skipped
        assert ("cn_stock", "600007.SH") in skipped
        for not_ok in ("600002.SH", "600003.SH", "600004.SH", "600005.SH", "600006.SH", "699999.SH"):
            assert ("cn_stock", not_ok) not in skipped
        assert len(skipped) == 1052

        # Higher calc_version excludes v1 rows; force_refresh skips nothing.
        assert await skip_set(SESSION_T, [("cn_stock", "600007.SH")], calc_version=2, db=adb) == set()
        assert await skip_set(SESSION_T, all_members, force_refresh=True, db=adb) == set()
    finally:
        await adb.dispose_analytics_engine()


async def test_roster_counts_and_counts_for_roster_provisional_fresh_only(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    try:
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)
        t_rec = datetime(2026, 12, 14, 15, 55, 0, tzinfo=CN_TZ)
        t_ver = datetime(2026, 12, 14, 18, 5, 0, tzinfo=CN_TZ)

        acq = await acquire_run(
            SESSION_T, "scope:cn_stock:exchange", "cn", t0, WINDOW_END_T, 3600, cutoff=CUTOFF_OK, db=adb
        )
        assert acq.run_id and acq.run_token
        members = [
            RosterMember("cn_stock", "600000.SH", "SSE"),
            RosterMember("cn_stock", "600001.SH", "SSE"),
            RosterMember("cn_stock", "000001.SZ", "SZSE"),
            RosterMember("cn_stock", "000002.SZ", "SZSE"),
            RosterMember("cn_stock", "000003.SZ", "SZSE"),
        ]
        # While building, neither roster_counts nor counts_for_roster reads it!
        await begin_roster(acq.run_id, acq.run_token, 5, compute_roster_hash(members), t0, cutoff=CUTOFF_OK, db=adb)
        await append_roster_batch(acq.run_id, acq.run_token, members, t0, cutoff=CUTOFF_OK, db=adb)
        assert await roster_counts(acq.run_id, db=adb) == {}
        assert await counts_for_roster(acq.run_id, db=adb) is None

        await publish_roster(acq.run_id, acq.run_token, t0, cutoff=CUTOFF_OK, db=adb)
        assert await roster_counts(acq.run_id, db=adb) == {"SSE": 2, "SZSE": 3}

        await upsert_indicators(
            acq.run_id,
            acq.run_token,
            [
                _make_row("600000.SH", read_at=t0),  # provisional (0)
                _make_row("600001.SH", read_at=t0),  # -> reconciled (1)
                _make_row("000001.SZ", read_at=t_ver),  # verified (2)
                _make_row("000002.SZ", is_fresh=False, last_bar_date=date(2026, 12, 11)),  # stale!
            ],
            t0,
            cutoff=CUTOFF_OK,
            db=adb,
        )
        await upsert_indicators(
            acq.run_id, acq.run_token, [_make_row("600001.SH", read_at=t_rec)], t0, cutoff=CUTOFF_OK, db=adb
        )
        cnts = await counts_for_roster(acq.run_id, db=adb)
        assert cnts is not None
        assert (cnts.expected, cnts.fresh, cnts.stale, cnts.missing) == (5, 3, 1, 1)
        # Stale row (000002.SZ) MUST NOT be counted in provisional!
        assert (cnts.provisional, cnts.reconciled, cnts.verified) == (1, 1, 1)
    finally:
        await adb.dispose_analytics_engine()


# ---- 2. prior_exchange_counts & roster_anchor (D4 priority + integer math) --


async def test_prior_exchange_counts_and_roster_anchor_full_priority_and_integer_math(tmp_path: Path):
    adb, db_path = await _make_adb(tmp_path)
    try:
        # 1. First-run built-in floor: SSE -> (2100*100)//97 = 2164; SZSE -> (2700*100)//97 = 2783.
        a_sse = await roster_anchor("cn_stock", "SSE", config_baseline=None, db=adb)
        a_szse = await roster_anchor("cn_stock", "SZSE", config_baseline=None, db=adb)
        assert a_sse.source == "builtin_floor" and a_sse.effective_anchor == 2164
        assert a_sse.cas_tuple == (None, None, None)
        assert a_sse.passes_floor(2100) is True and a_sse.passes_floor(2099) is False
        assert a_szse.source == "builtin_floor" and a_szse.effective_anchor == 2783
        assert a_szse.passes_floor(2700) is True and a_szse.passes_floor(2699) is False

        # etf without config baseline raises ValueError (no built-in floor).
        with pytest.raises(ValueError, match="no roster anchor"):
            await roster_anchor("etf", "SSE", config_baseline=None, db=adb)

        # 2. Seed run 1 (day 1) as complete with SSE=2, SZSE=3, publishing first-run anchor 2783.
        d1 = date(2026, 12, 10)
        t1 = datetime(2026, 12, 10, 18, 5, 0, tzinfo=CN_TZ)
        w1 = datetime(2026, 12, 11, 0, 0, 0, tzinfo=CN_TZ)
        r1 = await acquire_run(
            d1, "scope:cn_stock:exchange", "cn", t1, w1, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert r1.run_id and r1.run_token
        m1 = [
            RosterMember("cn_stock", "600000.SH", "SSE"),
            RosterMember("cn_stock", "600001.SH", "SSE"),
            RosterMember("cn_stock", "000001.SZ", "SZSE"),
            RosterMember("cn_stock", "000002.SZ", "SZSE"),
            RosterMember("cn_stock", "000003.SZ", "SZSE"),
        ]
        await _publish_roster(
            adb, r1.run_id, r1.run_token, m1, t1, anchor_cas=[a_szse.to_cas(2700)]
        )
        await upsert_indicators(
            r1.run_id, r1.run_token, [_make_row(m.code, session_date=d1, read_at=t1) for m in m1],
            t1, cutoff=CUTOFF_OK, db=adb,
        )
        assert (await finish_run(r1.run_id, r1.run_token, t1, cutoff=CUTOFF_OK, db=adb)).status == "complete"

        # Second run reads ratchet anchor 2783: exact 2700 STILL passes (270000 >= 97*2783=269951), 2699 fails!
        a_szse_2 = await roster_anchor("cn_stock", "SZSE", config_baseline=None, db=adb)
        assert a_szse_2.source == "ratchet" and a_szse_2.effective_anchor == 2783
        assert a_szse_2.cas_tuple == (2783, None, None)
        assert a_szse_2.passes_floor(2700) is True and a_szse_2.passes_floor(2699) is False

        # Day 2 fails (hard failure) -> prior_exchange_counts MUST ignore failed runs & use day 1!
        d2 = date(2026, 12, 11)
        t2 = datetime(2026, 12, 11, 18, 5, 0, tzinfo=CN_TZ)
        w2 = datetime(2026, 12, 14, 0, 0, 0, tzinfo=CN_TZ)
        r2 = await acquire_run(
            d2, "scope:cn_stock:exchange", "cn", t2, w2, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert r2.run_id and r2.run_token
        await _publish_roster(adb, r2.run_id, r2.run_token, [RosterMember("cn_stock", "600000.SH", "SSE")], t2)
        await finish_run(r2.run_id, r2.run_token, t2, hard_error_code="db_busy", cutoff=CUTOFF_OK, db=adb)
        assert await prior_exchange_counts("scope:cn_stock:exchange", db=adb) == {"SSE": 2, "SZSE": 3}

        # 3. Config baseline seeds ONCE when changed, then stays ratchet when unchanged!
        a_seed = await roster_anchor("cn_stock", "SZSE", config_baseline=2900, db=adb)
        assert a_seed.source == "config_seed" and a_seed.effective_anchor == 2900
        assert a_seed.config_baseline_to_seed == 2900 and a_seed.cas_tuple == (2783, None, None)

        d3 = date(2026, 12, 14)
        t3 = datetime(2026, 12, 14, 18, 5, 0, tzinfo=CN_TZ)
        r3 = await acquire_run(
            d3, "scope:cn_stock:exchange", "cn", t3, WINDOW_END_T, 1800, cutoff=CUTOFF_OK, db=adb
        )
        assert r3.run_id and r3.run_token
        await _publish_roster(adb, r3.run_id, r3.run_token, m1, t3, anchor_cas=[a_seed.to_cas(2900)])
        # Unchanged config (2900 == roster_config_seen) -> source is 'ratchet', not 'config_seed'!
        a_same = await roster_anchor("cn_stock", "SZSE", config_baseline=2900, db=adb)
        assert a_same.source == "ratchet" and a_same.effective_anchor == 2900
        assert a_same.config_baseline_to_seed is None

        # 4. Pending override beats BOTH config change and historical prior_exchange_counts!
        ov = create_roster_override(
            db_path,
            scope_key="scope:cn_stock:exchange",
            exchange="SZSE",
            count=2800,
            prior_gate_count=2805,
            reason="delistings",
            by="admin",
            config_baseline_value=2900,
        )
        a_ov = await roster_anchor("cn_stock", "SZSE", config_baseline=3100, db=adb)
        assert a_ov.source == "override" and a_ov.effective_anchor == 2800
        assert a_ov.cas_tuple == (2800, 2900, ov.override_id)
        assert a_ov.prior_gate_count == 2805
        # prior_exchange_counts uses override.prior_gate_count for SZSE while keeping SSE from run 1!
        assert await prior_exchange_counts("scope:cn_stock:exchange", db=adb) == {
            "SSE": 2,
            "SZSE": 2805,
        }
    finally:
        await adb.dispose_analytics_engine()


# ---- 3. latest_covered_date & 500-day backlog VM-step parity ----------------


async def test_latest_covered_date_fallback_mixed_unsettled_and_500_day_vm_steps_parity(
    tmp_path: Path,
):
    """Compare SQLite VM steps (via native progress_handler(..., 1)) for BOTH
    ``latest_covered_date`` paths on a 10-day DB vs a 500-day DB with 400 recent
    unsettled days: both paths MUST execute identical O(1) VM steps."""

    async def _seed_and_measure(name: str, total_days: int, unsettled_recent: int) -> tuple[date, int, int]:
        adb, db_path = await _make_adb(tmp_path, name=name)
        try:
            base = date(2025, 1, 1)
            settled_cutoff = total_days - unsettled_recent
            expected_latest_settled = base + timedelta(days=settled_cutoff - 1)
            async with adb.analytics_session() as s:
                for i in range(total_days):
                    d = base + timedelta(days=i)
                    is_settled = i < settled_cutoff
                    s.add(
                        DailyIndicatorDayStats(
                            session_date=d,
                            type="cn_stock",
                            rows=100,
                            provisional_rows=0 if is_settled else 15,
                            reconciled_rows=100 if is_settled else 85,
                        )
                    )
                    if is_settled:
                        s.add(
                            DailyIndicatorSettledCovered(
                                type="cn_stock",
                                session_date=d,
                                scope_key="scope:cn_stock:exchange",
                            )
                        )
                await s.commit()

            # 1. Verify primary (covered) lookup returns the exact latest settled date.
            got_cov = await latest_covered_date("cn_stock", db=adb)
            assert got_cov.session_date == expected_latest_settled
            assert got_cov.scope_key == "scope:cn_stock:exchange"

            # Measure exact SQLite VM steps via native progress_handler(cb, 1) on primary & fallback.
            raw = sqlite3.connect(str(db_path))
            try:
                steps_primary = [0]
                raw.set_progress_handler(lambda: (steps_primary.__setitem__(0, steps_primary[0] + 1), 0)[1], 1)
                row_p = raw.execute(
                    "SELECT session_date, scope_key FROM daily_indicator_settled_covered "
                    "WHERE type = ? ORDER BY session_date DESC LIMIT 1",
                    ("cn_stock",),
                ).fetchone()
                raw.set_progress_handler(None, 0)
                assert row_p == (expected_latest_settled.isoformat(), "scope:cn_stock:exchange")

                steps_fallback = [0]
                raw.set_progress_handler(lambda: (steps_fallback.__setitem__(0, steps_fallback[0] + 1), 0)[1], 1)
                row_f = raw.execute(_LATEST_FALLBACK_SQL, {"t": "cn_stock"}).fetchone()
                raw.set_progress_handler(None, 0)
                assert row_f == (expected_latest_settled.isoformat(),)
            finally:
                raw.close()

            # 2. Remove settled_covered rows and verify fallback returns exact same date with scope_key=None.
            async with adb.analytics_session() as s:
                await s.execute(text("DELETE FROM daily_indicator_settled_covered"))
                await s.commit()
            got_fb = await latest_covered_date("cn_stock", db=adb)
            assert got_fb.session_date == expected_latest_settled and got_fb.scope_key is None
            return expected_latest_settled, steps_primary[0], steps_fallback[0]
        finally:
            await adb.dispose_analytics_engine()

    _, p_10, fb_10 = await _seed_and_measure("small10.db", total_days=10, unsettled_recent=3)
    _, p_500, fb_500 = await _seed_and_measure("backlog500.db", total_days=500, unsettled_recent=400)
    # O(1) parity: 500-day backlog (400 unsettled) executes same bounded VM steps as 10-day DB!
    assert abs(p_500 - p_10) <= 5, f"primary steps drifted: 10d={p_10}, 500d={p_500}"
    assert abs(fb_500 - fb_10) <= 5, f"fallback steps drifted: 10d={fb_10}, 500d={fb_500}"


# ---- 4. snapshot_page: keyset asc/desc/ties/NULL-tail/code, single snapshot -


async def test_snapshot_page_keyset_all_modes_float_hex_null_tail_and_cursor_errors(
    tmp_path: Path,
):
    adb, _ = await _make_adb(tmp_path)
    try:
        t_ver = datetime(2026, 12, 14, 18, 5, 0, tzinfo=CN_TZ)
        t_pre = datetime(2026, 12, 14, 15, 45, 0, tzinfo=CN_TZ)

        # Empty DB returns stored_session_date=None, items=(), total=0.
        empty = await snapshot_page("cn_stock", db=adb)
        assert empty.stored_session_date is None and empty.total == 0 and empty.items == ()

        acq = await acquire_run(
            SESSION_T, "scope:cn_stock:exchange", "cn", t_ver, WINDOW_END_T, 3600, cutoff=CUTOFF_OK, db=adb
        )
        assert acq.run_id and acq.run_token

        # Craft rows covering: 1-ULP adjacent floats, exact ties across pages,
        # non-NULL -> NULL boundary, NULL tail spanning multiple pages, and a stale row.
        v_base = 0.5
        v_ulp = math.nextafter(v_base, math.inf)
        spec_rows = [
            ("600001.SH", True, t_ver, 0.9),
            ("600002.SH", True, t_ver, v_ulp),
            ("600003.SH", True, t_ver, v_base),
            ("600004.SH", True, t_ver, v_base),
            ("600005.SH", True, t_ver, v_base),
            ("600006.SH", True, t_ver, 0.1),
            ("600007.SH", True, t_ver, -0.25),
            ("600008.SH", True, t_ver, None),
            ("600009.SH", True, t_ver, None),
            ("600010.SH", True, t_ver, None),
            ("600011.SH", True, t_ver, None),
            ("600012.SH", True, t_ver, None),
            ("600013.SH", False, None, 0.7),  # stale!
        ]
        members = [RosterMember("cn_stock", c, "SSE") for c, _, _, _ in spec_rows]
        await _publish_roster(adb, acq.run_id, acq.run_token, members, t_ver)
        await upsert_indicators(
            acq.run_id,
            acq.run_token,
            [
                _make_row(
                    c,
                    is_fresh=fr,
                    last_bar_date=SESSION_T if fr else date(2026, 12, 11),
                    read_at=ra,
                    slope20=sl,
                )
                for c, fr, ra, sl in spec_rows
            ],
            t_ver,
            cutoff=CUTOFF_OK,
            db=adb,
        )
        await finish_run(acq.run_id, acq.run_token, t_ver + timedelta(seconds=5), cutoff=CUTOFF_OK, db=adb)

        # Follow keyset pages (limit=2) for every (sort, order, fresh_only) mode and assert
        # exact row-by-row identity against full in-memory Python sorting!
        for sort_col in ("slope20", "code"):
            for order in ("asc", "desc"):
                for fresh_only in (True, False):
                    collected = []
                    cur = None
                    pages = 0
                    while True:
                        page = await snapshot_page(
                            "cn_stock",
                            fresh_only=fresh_only,
                            sort=sort_col,
                            order=order,
                            limit=2,
                            cursor=cur,
                            db=adb,
                        )
                        pages += 1
                        assert page.session_date == SESSION_T
                        assert page.coverage is not None
                        assert page.coverage.scope_key == "scope:cn_stock:exchange"
                        collected.extend(page.items)
                        if page.next_cursor is None:
                            break
                        cur = page.next_cursor
                        assert pages < 20

                    expected_pool = [
                        (c, sl) for c, fr, _, sl in spec_rows if (fr or not fresh_only)
                    ]
                    if sort_col == "code":
                        expected_codes = sorted(
                            [c for c, _ in expected_pool], reverse=(order == "desc")
                        )
                    else:
                        non_null = sorted(
                            [(c, sl) for c, sl in expected_pool if sl is not None],
                            key=lambda x: (-x[1] if order == "desc" else x[1], x[0]),
                        )
                        nulls = sorted([c for c, sl in expected_pool if sl is None])
                        expected_codes = [c for c, _ in non_null] + nulls

                    assert [it.code for it in collected] == expected_codes, (
                        f"mismatch for sort={sort_col} order={order} fresh_only={fresh_only}"
                    )

        # Empty codes filter still returns stored_session_date, revision, coverage!
        empty_filter = await snapshot_page("cn_stock", codes=["999999.SH"], db=adb)
        assert empty_filter.total == 0 and empty_filter.items == ()
        assert empty_filter.coverage is not None and empty_filter.stored_session_date == SESSION_T

        # Cursor validation errors: tampered -> 422 cursor_invalid, mismatch -> 422 cursor_mismatch,
        # snapshot revision bump -> 409 snapshot_changed!
        p1 = await snapshot_page("cn_stock", sort="slope20", order="desc", limit=3, db=adb)
        assert p1.next_cursor is not None
        with pytest.raises(CursorInvalidError):
            await snapshot_page("cn_stock", sort="slope20", order="desc", limit=3, cursor=p1.next_cursor[:-2] + "AA", db=adb)
        with pytest.raises(CursorInvalidError):
            await snapshot_page("cn_stock", sort="slope20", order="desc", limit=3, cursor="x" * 1025, db=adb)
        with pytest.raises(CursorMismatchError):
            await snapshot_page("cn_stock", sort="eff25", order="desc", limit=3, cursor=p1.next_cursor, db=adb)
        with pytest.raises(CursorMismatchError):
            await snapshot_page("cn_stock", sort="slope20", order="asc", limit=3, cursor=p1.next_cursor, db=adb)
        with pytest.raises(CursorMismatchError):
            await snapshot_page("cn_stock", sort="slope20", order="desc", fresh_only=False, limit=3, cursor=p1.next_cursor, db=adb)

        # Write a fresh provisional row on another code -> bumps snapshot_revision -> 409 on old cursor,
        # and explicit session_date read with fresh_only=False distinguishes stale (provisional=False)
        # from fresh provisional (provisional=True)!
        rt = await acquire_run(
            SESSION_T, "code:cn_stock:600099.SH", "cn", t_pre, WINDOW_END_T, 900, cutoff=CUTOFF_OK, db=adb
        )
        assert rt.run_id and rt.run_token
        await upsert_indicators(
            rt.run_id, rt.run_token, [_make_row("600099.SH", read_at=t_pre)], t_pre, cutoff=CUTOFF_OK, db=adb
        )
        with pytest.raises(SnapshotChangedError):
            await snapshot_page("cn_stock", sort="slope20", order="desc", limit=3, cursor=p1.next_cursor, db=adb)

        exp_page = await snapshot_page(
            "cn_stock", session_date=SESSION_T, codes=["600013.SH", "600099.SH"], fresh_only=False, db=adb
        )
        by_code = {it.code: it for it in exp_page.items}
        assert by_code["600013.SH"].is_fresh is False and by_code["600013.SH"].provisional is False
        assert by_code["600099.SH"].is_fresh is True and by_code["600099.SH"].provisional is True
        assert not hasattr(by_code["600099.SH"], "bar_fp")
        assert not hasattr(by_code["600099.SH"], "read_at")
    finally:
        await adb.dispose_analytics_engine()


# ---- 5. history, list_runs visibility, and retry_candidates -----------------


async def test_history_list_runs_visibility_and_retry_candidates(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    try:
        # Seed 3 days of history for 600000.SH (including 1 stale day) -> ascending order.
        days = [date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 14)]
        for idx, d in enumerate(days):
            t_d = datetime(d.year, d.month, d.day, 18, 5, 0, tzinfo=CN_TZ)
            w_d = datetime(d.year, d.month, d.day, 23, 59, 0, tzinfo=CN_TZ)
            r = await acquire_run(d, "scope:cn_stock:catalogue", "cn", t_d, w_d, 900, cutoff=CUTOFF_OK, db=adb)
            assert r.run_id and r.run_token
            await upsert_indicators(
                r.run_id,
                r.run_token,
                [
                    _make_row(
                        "600000.SH",
                        session_date=d,
                        is_fresh=(idx != 1),
                        last_bar_date=date(2026, 12, 10) if idx == 1 else d,
                        read_at=t_d,
                        close=10.0 + idx,
                    )
                ],
                t_d,
                cutoff=CUTOFF_OK,
                db=adb,
            )
            await finish_run(r.run_id, r.run_token, t_d + timedelta(seconds=5), hard_error_code="db_busy" if idx == 0 else None, error="raw secret err" if idx == 0 else None, cutoff=CUTOFF_OK, db=adb)

        h2 = await history("cn_stock", "600000.SH", days=2, db=adb)
        assert [it.session_date for it in h2] == [date(2026, 12, 11), date(2026, 12, 14)]
        assert h2[0].is_fresh is False and h2[0].provisional is False

        # Seed private group + code runs for list_runs visibility & admin tests.
        t0 = datetime(2026, 12, 14, 15, 43, 0, tzinfo=CN_TZ)
        rg_a = await acquire_run(SESSION_T, "group:uuid-a", "cn", t0, WINDOW_END_T, 900, job_id=1, job_fingerprint="fp11111111111111", cutoff=CUTOFF_OK, db=adb)
        rg_null = await acquire_run(SESSION_T, "group:uuid-null", "cn", t0, WINDOW_END_T, 900, job_id=2, job_fingerprint="fp22222222222222", cutoff=CUTOFF_OK, db=adb)
        rc_priv = await acquire_run(SESSION_T, "code:cn_stock:600000.SH", "cn", t0, WINDOW_END_T, 900, job_id=3, job_fingerprint="fp33333333333333", cutoff=CUTOFF_OK, db=adb)
        assert rg_a.run_id and rg_a.run_token and rg_null.run_id and rg_null.run_token and rc_priv.run_id and rc_priv.run_token

        await _publish_roster(adb, rg_a.run_id, rg_a.run_token, [RosterMember("cn_stock", "600001.SH", "SSE")], t0, owner_subject="sid-alice", group_uuid="uuid-a")
        await upsert_indicators(rg_a.run_id, rg_a.run_token, [_make_row("600001.SH", read_at=t0)], t0, cutoff=CUTOFF_OK, db=adb)
        await finish_run(rg_a.run_id, rg_a.run_token, t0 + timedelta(seconds=5), hard_error_code="db_busy", error="internal detail", cutoff=CUTOFF_OK, db=adb)

        await _publish_roster(adb, rg_null.run_id, rg_null.run_token, [RosterMember("cn_stock", "600002.SH", "SSE")], t0, owner_subject=None, group_uuid="uuid-null")
        await upsert_indicators(rg_null.run_id, rg_null.run_token, [_make_row("600002.SH", read_at=t0)], t0, cutoff=CUTOFF_OK, db=adb)
        await finish_run(rg_null.run_id, rg_null.run_token, t0 + timedelta(seconds=5), cutoff=CUTOFF_OK, db=adb)

        await _publish_roster(adb, rc_priv.run_id, rc_priv.run_token, [RosterMember("cn_stock", "600003.SH", "SSE")], t0)
        await finish_run(rc_priv.run_id, rc_priv.run_token, t0 + timedelta(seconds=5), cutoff=CUTOFF_OK, db=adb)

        admins = ["boss"]
        boss_write = _make_principal("boss", "sid-boss", WRITE_SCOPE)
        boss_read = _make_principal("boss", "sid-boss", READ_SCOPE)
        alice = _make_principal("alice", "sid-alice", WRITE_SCOPE)
        bob_null = _make_principal("bob", None, WRITE_SCOPE)

        assert is_analytics_admin(boss_write, analytics_admins=admins) is True
        assert is_analytics_admin(boss_read, analytics_admins=admins) is False
        assert is_analytics_admin(alice, analytics_admins=admins) is False

        # Non-admin (including admin user with read PAT!) gets 403 on include_error=True.
        with pytest.raises(AnalyticsForbiddenError):
            await list_runs(boss_read, include_error=True, analytics_admins=admins, cutoff=CUTOFF_OK, db=adb)
        with pytest.raises(AnalyticsForbiddenError):
            await list_runs(alice, include_error=True, analytics_admins=admins, cutoff=CUTOFF_OK, db=adb)

        # Admin sees all scopes & sanitized error when include_error=True.
        admin_runs = await list_runs(boss_write, include_error=True, analytics_admins=admins, cutoff=CUTOFF_OK, db=adb)
        assert {r.scope_key for r in admin_runs} >= {"scope:cn_stock:catalogue", "group:uuid-a", "group:uuid-null", "code:cn_stock:600000.SH"}
        assert any(r.scope_key == "group:uuid-a" and r.error == "internal detail" for r in admin_runs)

        # Alice sees scope:* and her own group:uuid-a, NEVER group:uuid-null or code:*, and error=None.
        alice_runs = await list_runs(alice, analytics_admins=admins, cutoff=CUTOFF_OK, db=adb)
        alice_scopes = {r.scope_key for r in alice_runs}
        assert "scope:cn_stock:catalogue" in alice_scopes and "group:uuid-a" in alice_scopes
        assert "group:uuid-null" not in alice_scopes and "code:cn_stock:600000.SH" not in alice_scopes
        assert all(r.error is None for r in alice_runs)

        # NULL caller subject_id fails closed: sees ONLY scope:*, NOT even group:uuid-null!
        bob_runs = await list_runs(bob_null, analytics_admins=admins, cutoff=CUTOFF_OK, db=adb)
        assert {r.scope_key for r in bob_runs} == {"scope:cn_stock:catalogue"}

        # retry_candidates(now):
        # - Before 15:30 -> empty (window not open).
        assert await retry_candidates(datetime(2026, 12, 14, 15, 29, 59, tzinfo=CN_TZ), db=adb) == []
        # - At 17:59:59 (< VERIFY_AT) -> reconcile only (group:uuid-null is unreconciled; group:uuid-a is failed!).
        c_pre = await retry_candidates(datetime(2026, 12, 14, 17, 59, 59, tzinfo=CN_TZ), db=adb)
        assert [(c.scope_key, c.kind) for c in c_pre] == [("group:uuid-null", "reconcile")]
        # - At exact 18:00:00 (>= VERIFY_AT) -> verify INCLUDES failed scope (group:uuid-a) with fresh level-0 row!
        c_at = await retry_candidates(datetime(2026, 12, 14, 18, 0, 0, tzinfo=CN_TZ), db=adb)
        pairs = {(c.scope_key, c.kind) for c in c_at}
        assert ("group:uuid-a", "verify") in pairs
        assert ("group:uuid-null", "reconcile") in pairs and ("group:uuid-null", "verify") in pairs
        # non_session is never a retry candidate.
        await record_non_session(SESSION_T, "scope:etf:catalogue", "cn", t0, job_id=9, job_fingerprint="fp99999999999999", cutoff=CUTOFF_OK, db=adb)
        c_after = await retry_candidates(datetime(2026, 12, 14, 18, 5, 0, tzinfo=CN_TZ), db=adb)
        assert all(c.scope_key != "scope:etf:catalogue" for c in c_after)
    finally:
        await adb.dispose_analytics_engine()


async def test_snapshot_page_explicit_begin_single_snapshot_isolation(tmp_path: Path):
    """A concurrent commit between ``total`` and the page query MUST NOT leak
    into the same ``snapshot_page`` response (explicit ``BEGIN`` snapshot)."""
    adb, _ = await _make_adb(tmp_path)
    try:
        t_ver = datetime(2026, 12, 14, 18, 5, 0, tzinfo=CN_TZ)
        acq = await acquire_run(
            SESSION_T, "scope:cn_stock:exchange", "cn", t_ver, WINDOW_END_T, 3600, cutoff=CUTOFF_OK, db=adb
        )
        assert acq.run_id and acq.run_token
        members = [RosterMember("cn_stock", f"{600000 + i:06d}.SH", "SSE") for i in range(5)]
        await _publish_roster(adb, acq.run_id, acq.run_token, members, t_ver)
        await upsert_indicators(
            acq.run_id,
            acq.run_token,
            [_make_row(m.code, read_at=t_ver) for m in members[:3]],
            t_ver,
            cutoff=CUTOFF_OK,
            db=adb,
        )
        await finish_run(acq.run_id, acq.run_token, t_ver + timedelta(seconds=5), cutoff=CUTOFF_OK, db=adb)

        # Acquire a second writer ready to commit 2 more rows mid-read.
        acq2 = await acquire_run(
            SESSION_T, "code:cn_stock:600003.SH", "cn", t_ver + timedelta(seconds=10), WINDOW_END_T, 3600,
            cutoff=CUTOFF_OK, db=adb,
        )
        assert acq2.run_id and acq2.run_token

        injected = [False]
        async with adb.analytics_session() as read_sess:
            orig_exec = read_sess.execute

            async def _spy_exec(stmt, *args, **kwargs):
                res = await orig_exec(stmt, *args, **kwargs)
                sql_str = str(stmt)
                if not injected[0] and "count(*)" in sql_str.lower():
                    injected[0] = True
                    # Commit 2 new rows on a separate connection AFTER total was read!
                    await upsert_indicators(
                        acq2.run_id,
                        acq2.run_token,
                        [_make_row("600003.SH", read_at=t_ver), _make_row("600004.SH", read_at=t_ver)],
                        t_ver + timedelta(seconds=15),
                        cutoff=CUTOFF_OK,
                        db=adb,
                    )
                return res

            read_sess.execute = _spy_exec  # type: ignore[method-assign]
            page = await snapshot_page("cn_stock", limit=10, session=read_sess)

        assert injected[0] is True
        # Snapshot saw pre-commit state: total == 3 AND items == 3 (NOT 5)!
        assert page.total == 3 and len(page.items) == 3
        # Next fresh read sees all 5!
        page_after = await snapshot_page("cn_stock", limit=10, db=adb)
        assert page_after.total == 5 and len(page_after.items) == 5
    finally:
        await adb.dispose_analytics_engine()


# ---- 6. Task 2.4 prune_expired: 5-table batching, concurrent reader, leases -


async def _seed_full_day(
    adb: AnalyticsDatabase,
    d: date,
    n_rows: int,
    *,
    n_intents: int = 2,
    scope_key: str = "scope:cn_stock:exchange",
    cutoff: date = date(2020, 1, 1),
) -> int:
    t_ver = datetime(d.year, d.month, d.day, 18, 5, 0, tzinfo=CN_TZ)
    w_end = datetime(d.year, d.month, d.day, 23, 59, 0, tzinfo=CN_TZ)
    acq = await acquire_run(
        d, scope_key, "cn", t_ver, w_end, 1800,
        job_id=50, job_fingerprint="fp50505050505050", cutoff=cutoff, db=adb,
    )
    assert acq.run_id and acq.run_token
    members = [RosterMember("cn_stock", f"{600000 + i:06d}.SH", "SSE") for i in range(n_rows)]
    await _publish_roster(adb, acq.run_id, acq.run_token, members, t_ver, cutoff=cutoff)
    rows = [_make_row(m.code, session_date=d, read_at=t_ver) for m in members]
    await upsert_indicators(acq.run_id, acq.run_token, rows, t_ver, cutoff=cutoff, db=adb)
    await finish_run(acq.run_id, acq.run_token, t_ver + timedelta(seconds=5), cutoff=cutoff, db=adb)
    # Seed n_intents historical (retired) retry intents on this date.
    async with adb.analytics_session() as s:
        for seq in range(1, n_intents + 1):
            s.add(
                DailyIndicatorRetryIntent(
                    run_id=acq.run_id,
                    session_date=d,
                    scope_key=scope_key,
                    kind="reconcile",
                    job_id=50,
                    job_fingerprint="fp50505050505050",
                    seq=seq,
                    state="retired",
                    created_at=t_ver.astimezone(UTC).replace(tzinfo=None),
                )
            )
        await s.commit()
    return acq.run_id


async def test_prune_expired_90d_boundary_5_tables_and_concurrent_reader_mid_prune(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    try:
        # Three dates: d_prev (older than d_expired, will be kept by NOT deleting it? No:
        # keep d_keep == cutoff and d_newer > cutoff; let's ALSO test T_max < cutoff being
        # the ONLY newest covered date when cutoff advances past everything!)
        cutoff = date(2026, 9, 15)
        d_older = date(2026, 9, 13)  # < cutoff (expired)
        d_exp = date(2026, 9, 14)  # 91d ago (< cutoff, expired, > 500 rows across tables!)
        d_eq = date(2026, 9, 15)  # == cutoff (MUST BE RETAINED!)

        await _seed_full_day(adb, d_older, 10, n_intents=2)
        await _seed_full_day(adb, d_exp, 620, n_intents=510)
        await _seed_full_day(adb, d_eq, 10, n_intents=2)

        # Verify concurrent reader invariant: pretend d_exp is the LATEST settled covered date
        # by temporarily using cutoff = date(2026, 9, 15) on a DB where d_eq isn't settled yet,
        # OR test directly with a dedicated DB where T_exp is the max date and T_prev is second!
        adb_mid, _ = await _make_adb(tmp_path, name="mid_prune.db")
        try:
            d_prev = date(2026, 9, 10)
            d_top = date(2026, 9, 11)
            await _seed_full_day(adb_mid, d_prev, 10, n_intents=1)
            await _seed_full_day(adb_mid, d_top, 620, n_intents=1)
            # Confirm d_top is currently the latest covered date.
            assert (await latest_covered_date("cn_stock", db=adb_mid)).session_date == d_top

            # Prune ONLY d_top by setting cutoff = d_top + 1? Wait: cutoff > d_top would also expire d_prev.
            # So inject a live lease on d_prev (or test d_top removed first when d_prev is == cutoff?
            # Even better: d_prev == date(2026, 9, 10) is older; test with d_top = 2026-09-14 < cutoff 2026-09-15
            # while d_prev is ALREADY deleted or d_keep = 2026-09-10 is protected by active lease!
            # Better yet: d_top is 2026-09-11 (< cutoff 2026-09-12) and we protect d_prev with active lease
            # OR let d_prev be 2026-09-10 and pause after d_top's first batch with cutoff=2026-09-12!
            # Wait: prune processes oldest date first (d_prev then d_top), so make d_prev the older date
            # with active lease -> d_prev skipped, then d_top's FIRST batch runs -> after d_top batch 1,
            # latest_covered_date MUST return d_prev (NOT half-pruned d_top!)!
            now_ref = datetime(2026, 12, 14, 16, 0, 0, tzinfo=CN_TZ)
            async with adb_mid.analytics_session() as s:
                await s.execute(
                    update(DailyIndicatorRun)
                    .where(DailyIndicatorRun.session_date == d_prev)
                    .values(
                        status="complete",  # keep d_prev covered
                    )
                )
                # Add a second running scope on d_prev with active lease so prune skips d_prev!
                s.add(
                    DailyIndicatorRun(
                        session_date=d_prev,
                        scope_key="code:cn_stock:600000.SH",
                        venue="cn",
                        status="running",
                        attempts=1,
                        reconcile_runs=0,
                        verify_runs=0,
                        run_token="live-tok-prev",
                        lease_until=(now_ref + timedelta(seconds=60)).astimezone(UTC).replace(tzinfo=None),
                        roster_state="none",
                        adjustment="qfq",
                        calculator_version=CALC_VERSION,
                    )
                )
                await s.commit()

            mid_checks: list[tuple[str, date | None, int, int, int]] = []
            fake_clock = [1000.0]

            async def _on_batch(d: date, stage: str, batch_num: int) -> None:
                if d == d_top and stage == "first_batch":
                    async with adb_mid.analytics_session() as s:
                        sc_cnt = (
                            await s.execute(
                                select(func.count())
                                .select_from(DailyIndicatorSettledCovered)
                                .where(DailyIndicatorSettledCovered.session_date == d_top)
                            )
                        ).scalar_one()
                        ds_cnt = (
                            await s.execute(
                                select(func.count())
                                .select_from(DailyIndicatorDayStats)
                                .where(DailyIndicatorDayStats.session_date == d_top)
                            )
                        ).scalar_one()
                        ind_rem = (
                            await s.execute(
                                select(func.count())
                                .select_from(DailyIndicator)
                                .where(DailyIndicator.session_date == d_top)
                            )
                        ).scalar_one()
                    lcd = await latest_covered_date("cn_stock", db=adb_mid)
                    mid_checks.append((stage, lcd.session_date, int(sc_cnt), int(ds_cnt), int(ind_rem)))
                    # Simulate budget exhaustion right after batch 1!
                    fake_clock[0] = 1050.0

            res_stop = await prune_expired(
                date(2026, 9, 12),
                budget_s=30.0,
                now=now_ref,
                on_batch_committed=_on_batch,
                db=adb_mid,
                clock=lambda: fake_clock[0],
            )
            assert res_stop.budget_exhausted is True
            assert res_stop.dates_skipped_active_lease == (d_prev,)
            assert mid_checks == [("first_batch", d_prev, 0, 0, 120)]

            # Even after budget stop mid-prune, d_top cannot be revived by refresh_settled_covered or expire_stale_runs!
            assert (
                await refresh_settled_covered(d_top, "cn_stock", cutoff=date(2026, 9, 12), db=adb_mid)
                is False
            )
            await expire_stale_runs(now_ref + timedelta(seconds=10), cutoff=date(2026, 9, 12), db=adb_mid)
            assert (await latest_covered_date("cn_stock", db=adb_mid)).session_date == d_prev

            # Fallback path (with settled_covered cleared) ALSO never returns half-pruned d_top!
            async with adb_mid.analytics_session() as s:
                await s.execute(text("DELETE FROM daily_indicator_settled_covered"))
                await s.commit()
            assert (await latest_covered_date("cn_stock", db=adb_mid)).session_date == d_prev

            # Subsequent prune_expired round finishes the remaining 120 rows of d_top cleanly!
            res_finish = await prune_expired(
                date(2026, 9, 12), budget_s=30.0, now=now_ref, db=adb_mid
            )
            assert res_finish.budget_exhausted is False
            assert res_finish.deleted_indicators == 120
            assert d_top in res_finish.dates_pruned
        finally:
            await adb_mid.dispose_analytics_engine()

        # Now run full prune on main adb (d_older + d_exp pruned across all 5 tables; d_eq retained!).
        async with adb.analytics_session() as s:
            rev_before = int(
                (await s.execute(select(AnalyticsMeta.value).where(AnalyticsMeta.key == "snapshot_revision"))).scalar_one()
            )
        res = await prune_expired(cutoff, budget_s=30.0, db=adb)
        assert res.budget_exhausted is False
        assert set(res.dates_pruned) == {d_older, d_exp}
        assert res.deleted_indicators == 630
        assert res.deleted_run_members == 630
        assert res.deleted_retry_intents == 512
        assert res.deleted_runs == 2
        assert res.batches_committed >= 8  # > 500 indicators, members, and intents each split!

        async with adb.analytics_session() as s:
            rev_after = int(
                (await s.execute(select(AnalyticsMeta.value).where(AnalyticsMeta.key == "snapshot_revision"))).scalar_one()
            )
            assert rev_after == rev_before + res.batches_committed
            # d_eq (== cutoff) completely intact; d_older & d_exp completely gone!
            assert (await s.execute(select(func.count()).select_from(DailyIndicator).where(DailyIndicator.session_date < cutoff))).scalar_one() == 0
            assert (await s.execute(select(func.count()).select_from(DailyIndicator).where(DailyIndicator.session_date == d_eq))).scalar_one() == 10
            assert (await s.execute(select(func.count()).select_from(DailyIndicatorRun).where(DailyIndicatorRun.session_date == d_eq))).scalar_one() == 1
            assert (await s.execute(select(func.count()).select_from(DailyIndicatorRunMember))).scalar_one() == 10
            assert (await s.execute(select(func.count()).select_from(DailyIndicatorRetryIntent))).scalar_one() == 2
    finally:
        await adb.dispose_analytics_engine()


async def test_prune_expired_mid_batch_injected_active_lease_and_simulated_crash(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    try:
        d_exp = date(2026, 9, 10)
        cutoff = date(2026, 9, 15)
        now_ref = datetime(2026, 12, 14, 16, 0, 0, tzinfo=CN_TZ)
        await _seed_full_day(adb, d_exp, 620, n_intents=2)

        # Inject a live active lease right AFTER batch 1 commits -> batch 2 MUST detect it
        # inside BEGIN IMMEDIATE, roll back, and skip remaining rows of d_exp!
        async def _inject_lease_after_batch1(d: date, stage: str, _n: int) -> None:
            if d == d_exp and stage == "first_batch":
                async with adb.analytics_session() as s:
                    await s.execute(
                        update(DailyIndicatorRun)
                        .where(DailyIndicatorRun.session_date == d_exp)
                        .values(
                            status="running",
                            run_token="injected-live-tok",
                            lease_until=(now_ref + timedelta(seconds=60)).astimezone(UTC).replace(tzinfo=None),
                        )
                    )
                    await s.commit()

        res = await prune_expired(
            cutoff, budget_s=30.0, now=now_ref, on_batch_committed=_inject_lease_after_batch1, db=adb
        )
        assert res.dates_skipped_active_lease == (d_exp,)
        assert res.deleted_indicators == 500
        async with adb.analytics_session() as s:
            # Remaining 120 indicator rows + 620 members + run row were spared!
            assert (await s.execute(select(func.count()).select_from(DailyIndicator).where(DailyIndicator.session_date == d_exp))).scalar_one() == 120
            assert (await s.execute(select(func.count()).select_from(DailyIndicatorRun).where(DailyIndicatorRun.session_date == d_exp))).scalar_one() == 1
            # Yet settled_covered & day_stats are ALREADY 0 from batch 1!
            assert (await s.execute(select(func.count()).select_from(DailyIndicatorSettledCovered))).scalar_one() == 0
            assert (await s.execute(select(func.count()).select_from(DailyIndicatorDayStats))).scalar_one() == 0

        # Simulated mid-prune crash after batch 1 leaves DB consistent and latest_covered_date clean.
        adb_crash, _ = await _make_adb(tmp_path, name="crash.db")
        try:
            d_c = date(2026, 9, 10)
            await _seed_full_day(adb_crash, d_c, 600, n_intents=1)

            def _crash(_d: date, stage: str, _n: int) -> None:
                if stage == "first_batch":
                    raise RuntimeError("simulated process crash")

            with pytest.raises(RuntimeError, match="simulated process crash"):
                await prune_expired(cutoff, budget_s=30.0, on_batch_committed=_crash, db=adb_crash)
            assert (await latest_covered_date("cn_stock", db=adb_crash)).session_date is None
        finally:
            await adb_crash.dispose_analytics_engine()
    finally:
        await adb.dispose_analytics_engine()


# ---- 7. EXPLAIN QUERY PLAN checks (SEARCH only, zero table SCAN) ------------


async def test_explain_query_plans_search_only_no_table_scans(tmp_path: Path):
    """Capture LIVE SQL emitted by every Task 2.3 / 2.4 function and verify
    ``EXPLAIN QUERY PLAN`` uses ``SEARCH ... USING (PRIMARY KEY|INDEX|COVERING INDEX)``
    with zero ``SCAN`` on any analytics table."""
    adb, db_path = await _make_adb(tmp_path)
    try:
        # Seed minimal data so every read & prune path executes real statements.
        d_old = date(2026, 9, 10)
        await _seed_full_day(adb, d_old, 5, n_intents=1)
        await _seed_full_day(adb, SESSION_T, 5, n_intents=1)
        assert adb.engine is not None

        captured: list[tuple[str, tuple | dict]] = []

        @event.listens_for(adb.engine.sync_engine, "before_cursor_execute")
        def _capture(_conn, _cur, statement, parameters, _ctx, _em):
            upper = statement.lstrip().upper()
            if upper.startswith(("SELECT ", "DELETE ")):
                captured.append((statement, parameters))

        # Exercise every Task 2.3 read function (both primary & fallback latest_covered_date,
        # snapshot_page page 1 + keyset page 2, history, skip_set, roster_counts,
        # counts_for_roster, prior_exchange_counts, roster_anchor, list_runs scoped & unscoped,
        # retry_candidates) and Task 2.4 prune_expired!
        await latest_covered_date("cn_stock", db=adb)
        p1 = await snapshot_page("cn_stock", sort="slope20", order="desc", limit=2, db=adb)
        assert p1.next_cursor is not None
        await snapshot_page("cn_stock", sort="slope20", order="desc", limit=2, cursor=p1.next_cursor, db=adb)
        await history("cn_stock", "600000.SH", days=10, db=adb)
        await skip_set(SESSION_T, [("cn_stock", "600000.SH"), ("cn_stock", "600001.SH")], db=adb)
        await roster_counts(2, db=adb)
        await counts_for_roster(2, db=adb)
        await prior_exchange_counts("scope:cn_stock:exchange", db=adb)
        await roster_anchor("cn_stock", "SZSE", config_baseline=None, db=adb)
        boss = _make_principal("boss", "sid-boss", WRITE_SCOPE)
        await list_runs(boss, scope_key="scope:cn_stock:exchange", analytics_admins=["boss"], db=adb)
        await list_runs(boss, cutoff=CUTOFF_OK, analytics_admins=["boss"], db=adb)
        await retry_candidates(datetime(2026, 12, 14, 18, 5, 0, tzinfo=CN_TZ), db=adb)
        await prune_expired(date(2026, 9, 15), budget_s=30.0, db=adb)

        # Also force fallback path of latest_covered_date (when settled_covered is empty).
        async with adb.analytics_session() as s:
            await s.execute(text("DELETE FROM daily_indicator_settled_covered"))
            await s.commit()
        await latest_covered_date("cn_stock", db=adb)

        assert len(captured) >= 20
        raw = sqlite3.connect(str(db_path))
        try:
            saw_settled_pk = False
            saw_fallback_partial = False
            for sql, params in captured:
                details = [
                    r[3] for r in raw.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
                ]
                assert not any("SCAN " in d for d in details), (
                    f"unexpected SCAN in live SQL:\n{sql}\nplan={details}"
                )
                if any(
                    "SEARCH daily_indicator_settled_covered USING PRIMARY KEY" in d
                    for d in details
                ):
                    saw_settled_pk = True
                if any(
                    "SEARCH daily_indicator_day_stats USING INDEX ix_day_stats_settled" in d
                    for d in details
                ):
                    saw_fallback_partial = True
            assert saw_settled_pk is True
            assert saw_fallback_partial is True

            # Verify fallback SQL explicitly hits ix_day_stats_settled regardless of state.
            fb_plan = [
                r[3]
                for r in raw.execute(
                    "EXPLAIN QUERY PLAN " + _LATEST_FALLBACK_SQL.replace(":t", "?"),
                    ("cn_stock",),
                ).fetchall()
            ]
            assert any(
                "SEARCH daily_indicator_day_stats USING INDEX ix_day_stats_settled" in d
                for d in fb_plan
            )
        finally:
            raw.close()
    finally:
        await adb.dispose_analytics_engine()


async def test_run_read_tx_rejects_caller_session_already_in_transaction(tmp_path: Path):
    """T-99 Minor #1 regression: ``_run_read_tx`` MUST raise ``RuntimeError`` instead
    of silently rolling back a caller-supplied ``AsyncSession`` that is already in a
    transaction, leaving the caller's uncommitted write intact."""
    adb, _ = await _make_adb(tmp_path)
    try:
        async with adb.analytics_session() as s:
            await s.execute(text("BEGIN IMMEDIATE"))
            await s.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('caller_tx_sentinel', 77)")
            )
            assert s.in_transaction() is True

            with pytest.raises(RuntimeError, match="already inside an active transaction"):
                await snapshot_page("cn_stock", session=s)
            with pytest.raises(RuntimeError, match="already inside an active transaction"):
                await history("cn_stock", "600000.SH", session=s)

            # Caller's uncommitted write was NOT silently rolled back!
            await s.commit()

        async with adb.analytics_session() as verify_s:
            val = (
                await verify_s.execute(
                    select(AnalyticsMeta.value).where(AnalyticsMeta.key == "caller_tx_sentinel")
                )
            ).scalar_one()
            assert val == 77
    finally:
        await adb.dispose_analytics_engine()
