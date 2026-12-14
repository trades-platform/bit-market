"""SQLite ``EXPLAIN QUERY PLAN`` & O(1) VM-step release-gate verification (Task 6.5).

Implements openspec ``daily-indicator-snapshots`` Task 6.5 (and deployment
release gate Task 7.5 ③):

- Captures LIVE SQL emitted by every analytics read, retry-candidate,
  intent-claim, ``refresh_settled_covered``, and 5-table prune function and
  asserts ``EXPLAIN QUERY PLAN`` uses
  ``SEARCH <table> USING (PRIMARY KEY|INTEGER PRIMARY KEY|INDEX|COVERING INDEX) <expected>``
  with ZERO ``SCAN`` on any analytics table (``USE TEMP B-TREE FOR ORDER BY`` /
  ``DISTINCT`` / ``GROUP BY`` auxiliary lines are permitted).
- Verifies ``latest_covered_date`` hits:
  - ``SEARCH daily_indicator_settled_covered USING PRIMARY KEY (type=?)``
  - ``SEARCH daily_indicator_day_stats USING INDEX ix_day_stats_settled (type=?)``
  and asserts identical O(1) SQLite VM step counts (via native
  ``set_progress_handler(..., 1)``) between a 10-day DB (3 unsettled) and a
  500-day retention-backlog DB (400 recent unsettled).
- Verifies the per-batch prune commit invariant: after EVERY committed batch
  of ``prune_expired``, the date ``T`` being pruned has zero rows in both
  ``daily_indicator_settled_covered`` and ``daily_indicator_day_stats`` and is
  never returned by ``latest_covered_date``.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import event, func, select, text, update

from app.core.analytics_db import AnalyticsDatabase
from app.core.auth import Principal
from app.core.security import WRITE_SCOPE
from app.crud.daily_indicator import (
    RosterMember,
    acquire_run,
    append_roster_batch,
    begin_roster,
    compute_roster_hash,
    counts_for_roster,
    create_intent,
    expire_intents,
    finish_run,
    history,
    latest_covered_date,
    list_runs,
    mark_dispatching,
    prune_expired,
    publish_roster,
    recover_intents,
    refresh_settled_covered,
    retry_candidates,
    roster_counts,
    skip_set,
    snapshot_page,
    upsert_indicators,
)
from app.models.analytics import (
    DailyIndicator,
    DailyIndicatorDayStats,
    DailyIndicatorRetryIntent,
    DailyIndicatorRun,
    DailyIndicatorRunMember,
)
from app.services.indicators_snapshot import CALC_VERSION, ComputedIndicatorRow
from app.services.scheduler.runner import IntentOrigin

CN_TZ = ZoneInfo("Asia/Shanghai")
SESSION_T = date(2026, 12, 14)
CUTOFF_OK = date(2026, 9, 15)

#: Canonical plan pattern matching SQLite ``SEARCH <table> USING <index-kind> <spec>``.
_SEARCH_RE = re.compile(
    r"^SEARCH\s+(?P<table>\w+)\s+USING\s+"
    r"(?P<kind>INTEGER PRIMARY KEY|PRIMARY KEY|COVERING INDEX|INDEX)\s+"
    r"(?P<detail>.+)$"
)

#: All analytics tables; NONE may ever appear after ``SCAN `` in any query plan.
_ANALYTICS_TABLES = frozenset(
    {
        "daily_indicators",
        "daily_indicator_day_stats",
        "daily_indicator_settled_covered",
        "daily_indicator_runs",
        "daily_indicator_run_members",
        "daily_indicator_retry_intents",
        "daily_indicator_roster_overrides",
        "analytics_meta",
        "analytics_locks",
    }
)


def _sqlite_url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path.as_posix()}"


async def _make_adb(
    tmp_path: Path, name: str = "plans.db"
) -> tuple[AnalyticsDatabase, Path]:
    db_path = tmp_path / name
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "primary.db"),
        rate_limit_db_path=str(tmp_path / "rate.db"),
    )
    assert await adb.init_analytics_db() is True
    return adb, db_path


def _make_principal(
    username: str, subject_id: str | None, scope: str = WRITE_SCOPE
) -> Principal:
    return Principal(
        user=SimpleNamespace(username=username, subject_id=subject_id),  # type: ignore[arg-type]
        scope=scope,
    )


def _make_row(
    code: str,
    *,
    session_date: date = SESSION_T,
    inst_type: str = "cn_stock",
    is_fresh: bool = True,
    read_at: datetime | None = None,
    slope20: float | None = 0.25,
) -> ComputedIndicatorRow:
    return ComputedIndicatorRow(
        session_date=session_date,
        type=inst_type,
        code=code,
        last_bar_date=session_date,
        is_fresh=is_fresh,
        bar_fp="aaaaaaaaaaaaaaaa" if is_fresh else None,
        read_at=read_at if is_fresh else None,
        bars_count=160,
        gapped=False,
        source="tickflow",
        calc_version=CALC_VERSION,
        close=10.0,
        amount_20d_med=1e8,
        slope20=slope20,
        slope26=0.2,
        eff25=0.3,
        rsrs_z40=0.4,
        rsrs_z120=0.5,
    )


async def _seed_day(
    adb: AnalyticsDatabase,
    d: date,
    n_rows: int,
    *,
    scope_key: str = "scope:cn_stock:exchange",
    pre_verify: bool = False,
    include_null_tail: bool = False,
    n_intents: int = 0,
    cutoff: date = date(2020, 1, 1),
) -> int:
    t = datetime(d.year, d.month, d.day, 15 if pre_verify else 18, 45 if pre_verify else 5, tzinfo=CN_TZ)
    w = datetime(d.year, d.month, d.day, 23, 59, tzinfo=CN_TZ)
    acq = await acquire_run(
        d,
        scope_key,
        "cn",
        t,
        w,
        3600,
        job_id=21,
        job_fingerprint="fp21212121212121",
        cutoff=cutoff,
        db=adb,
    )
    assert acq.run_id and acq.run_token
    members = [RosterMember("cn_stock", f"{600000 + i:06d}.SH", "SSE") for i in range(n_rows)]
    rhash = compute_roster_hash(members)
    await begin_roster(acq.run_id, acq.run_token, n_rows, rhash, t, cutoff=cutoff, db=adb)
    await append_roster_batch(acq.run_id, acq.run_token, members, t, cutoff=cutoff, db=adb)
    await publish_roster(acq.run_id, acq.run_token, t, cutoff=cutoff, db=adb)
    rows = [
        _make_row(
            m.code,
            session_date=d,
            read_at=t,
            slope20=None if (include_null_tail and i >= n_rows - 4) else (1.0 - i * 0.05),
        )
        for i, m in enumerate(members)
    ]
    await upsert_indicators(acq.run_id, acq.run_token, rows, t, cutoff=cutoff, db=adb)
    await finish_run(acq.run_id, acq.run_token, t + timedelta(seconds=5), cutoff=cutoff, db=adb)
    if n_intents > 0:
        async with adb.analytics_session() as s:
            for seq in range(1, n_intents + 1):
                s.add(
                    DailyIndicatorRetryIntent(
                        run_id=acq.run_id,
                        session_date=d,
                        scope_key=scope_key,
                        kind="reconcile",
                        job_id=21,
                        job_fingerprint="fp21212121212121",
                        seq=seq,
                        state="retired",
                        created_at=t.astimezone(UTC).replace(tzinfo=None),
                    )
                )
            await s.commit()
    return acq.run_id


def _attach_sql_capture(adb: AnalyticsDatabase) -> list[tuple[str, object]]:
    assert adb.engine is not None
    captured: list[tuple[str, object]] = []

    @event.listens_for(adb.engine.sync_engine, "before_cursor_execute")
    def _on_exec(_conn, _cur, stmt, params, _ctx, _em):
        lead = stmt.lstrip().upper()
        if lead.startswith(("SELECT ", "UPDATE ", "DELETE ")):
            captured.append((stmt, params))

    return captured


def _explain_all(
    raw: sqlite3.Connection,
    captured: Sequence[tuple[str, object]],
) -> list[tuple[str, list[str]]]:
    """Explain every captured statement and assert ZERO ``SCAN`` on any analytics table."""
    results: list[tuple[str, list[str]]] = []
    for sql, params in captured:
        plan = [r[3] for r in raw.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]
        for line in plan:
            if line.startswith("SCAN "):
                # Any SCAN of an analytics table violates Task 6.5.
                parts = line.split()
                scanned = parts[1] if len(parts) > 1 else line
                assert scanned not in _ANALYTICS_TABLES, (
                    f"forbidden SCAN on analytics table {scanned!r}:\nSQL: {sql}\nPLAN: {plan}"
                )
            if line.startswith("SEARCH "):
                assert _SEARCH_RE.match(line), f"unexpected SEARCH plan shape: {line!r} ({sql})"
        results.append((sql, plan))
    return results


def _assert_has_plan(
    plans: Sequence[tuple[str, list[str]]],
    pattern: str,
    *,
    label: str,
) -> None:
    rx = re.compile(pattern)
    all_lines = [line for _sql, pl in plans for line in pl]
    assert any(rx.search(line) for line in all_lines), (
        f"missing expected plan for {label!r}: pattern={pattern!r}\n"
        f"observed unique plans:\n" + "\n".join(f"  {p}" for p in sorted(set(all_lines)))
    )


# ---- 1. Snapshot page (incl. keyset), total, and coverage -------------------


async def test_snapshot_page_keyset_total_and_coverage_query_plans(tmp_path: Path):
    adb, db_path = await _make_adb(tmp_path)
    try:
        await _seed_day(adb, SESSION_T, 12, include_null_tail=True)
        captured = _attach_sql_capture(adb)

        # Page 1 + keyset page 2 + NULL-tail page 3 across asc/desc + code sort + codes filter + explicit date.
        for sort_col in ("slope20", "code"):
            for order in ("asc", "desc"):
                p1 = await snapshot_page("cn_stock", sort=sort_col, order=order, limit=4, db=adb)
                assert p1.next_cursor is not None
                p2 = await snapshot_page(
                    "cn_stock", sort=sort_col, order=order, limit=4, cursor=p1.next_cursor, db=adb
                )
                assert p2.next_cursor is not None
                await snapshot_page(
                    "cn_stock", sort=sort_col, order=order, limit=4, cursor=p2.next_cursor, db=adb
                )

        # Explicit session_date + codes filter (exercises _load_full_scope_coverage_in_tx & IN filter).
        pf = await snapshot_page(
            "cn_stock",
            session_date=SESSION_T,
            codes=["600000.SH", "600001.SH", "600002.SH"],
            sort="slope20",
            order="desc",
            limit=2,
            db=adb,
        )
        assert pf.next_cursor is not None
        await snapshot_page(
            "cn_stock",
            session_date=SESSION_T,
            codes=["600000.SH", "600001.SH", "600002.SH"],
            sort="slope20",
            order="desc",
            limit=2,
            cursor=pf.next_cursor,
            db=adb,
        )

        raw = sqlite3.connect(str(db_path))
        try:
            plans = _explain_all(raw, captured)
            # Snapshot page & total: PK prefix (session_date, type)
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicators USING PRIMARY KEY \(session_date=\? AND type=\?",
                label="snapshot_page / total PK prefix",
            )
            # Revision lookup
            _assert_has_plan(
                plans,
                r"SEARCH analytics_meta USING (PRIMARY KEY|INDEX|COVERING INDEX) .*key=\?",
                label="snapshot_revision lookup",
            )
            # Coverage lookup via settled_covered PK + runs unique index (session_date, scope_key)
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_settled_covered USING PRIMARY KEY \(type=\? AND session_date=\?\)",
                label="coverage settled_covered PK",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_runs USING (INDEX|COVERING INDEX) "
                r"sqlite_autoindex_daily_indicator_runs_1 \(session_date=\? AND scope_key=\?\)",
                label="coverage exact run unique lookup",
            )
            # Total count statement specifically uses SEARCH (never SCAN)
            total_plans = [(s, pl) for s, pl in plans if "count(*)" in s.lower()]
            assert len(total_plans) >= 12
            _assert_has_plan(
                total_plans,
                r"SEARCH daily_indicators USING (PRIMARY KEY|COVERING INDEX ix_daily_indicators_type_code_date)",
                label="snapshot total count",
            )
        finally:
            raw.close()
    finally:
        await adb.dispose_analytics_engine()


# ---- 2. History, skip_set, roster_counts, counts_for_roster -----------------


async def test_history_skip_set_and_roster_counts_query_plans(tmp_path: Path):
    adb, db_path = await _make_adb(tmp_path)
    try:
        rid = await _seed_day(adb, SESSION_T, 8)
        captured = _attach_sql_capture(adb)

        await history("cn_stock", "600000.SH", days=30, db=adb)
        await skip_set(
            SESSION_T,
            [("cn_stock", "600000.SH"), ("cn_stock", "600001.SH"), ("cn_stock", "600002.SH")],
            db=adb,
        )
        await roster_counts(rid, db=adb)
        await counts_for_roster(rid, db=adb)

        raw = sqlite3.connect(str(db_path))
        try:
            plans = _explain_all(raw, captured)
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicators USING (INDEX|COVERING INDEX) "
                r"ix_daily_indicators_type_code_date \(type=\? AND code=\?\)",
                label="history (type, code, session_date)",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicators USING PRIMARY KEY \(session_date=\? AND type=\? AND code=\?\)",
                label="skip_set / counts_for_roster PK lookup",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_runs USING INTEGER PRIMARY KEY \(rowid=\?\)",
                label="roster_counts run_id PK",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_run_members USING PRIMARY KEY \(run_id=\?\)",
                label="roster_counts / counts_for_roster run_members PK",
            )
        finally:
            raw.close()
    finally:
        await adb.dispose_analytics_engine()


# ---- 3. latest_covered_date plans + 500-day backlog VM step parity ----------


async def test_latest_covered_date_query_plans_and_500_day_backlog_vm_step_parity(
    tmp_path: Path,
):
    async def _seed_and_measure(
        name: str, total_days: int, unsettled_recent: int
    ) -> tuple[int, int]:
        adb, db_path = await _make_adb(tmp_path, name=name)
        try:
            base = date(2025, 1, 1)
            settled_n = total_days - unsettled_recent
            expected_settled = base + timedelta(days=settled_n - 1)
            raw_seed = sqlite3.connect(str(db_path))
            try:
                raw_seed.execute("BEGIN")
                for i in range(total_days):
                    d = (base + timedelta(days=i)).isoformat()
                    is_settled = i < settled_n
                    raw_seed.execute(
                        "INSERT INTO daily_indicator_day_stats "
                        "(session_date, type, rows, provisional_rows, reconciled_rows) "
                        "VALUES (?, 'cn_stock', 20, ?, ?)",
                        (d, 0 if is_settled else 5, 20 if is_settled else 15),
                    )
                    if is_settled:
                        raw_seed.execute(
                            "INSERT INTO daily_indicator_settled_covered "
                            "(type, session_date, scope_key) "
                            "VALUES ('cn_stock', ?, 'scope:cn_stock:exchange')",
                            (d,),
                        )
                raw_seed.commit()
            finally:
                raw_seed.close()

            captured = _attach_sql_capture(adb)

            # 1) Primary covered lookup
            res_cov = await latest_covered_date("cn_stock", db=adb)
            assert res_cov.session_date == expected_settled
            assert res_cov.scope_key == "scope:cn_stock:exchange"
            cov_stmt = captured[-1]

            # 2) Clear settled_covered to exercise the partial-index fallback path
            async with adb.analytics_session() as s:
                await s.execute(text("DELETE FROM daily_indicator_settled_covered"))
                await s.commit()
            captured.clear()

            res_fb = await latest_covered_date("cn_stock", db=adb)
            assert res_fb.session_date == expected_settled
            assert res_fb.scope_key is None
            fb_stmt = next(
                (sql, p)
                for sql, p in captured
                if "daily_indicator_day_stats" in sql and "ix_day_stats_settled" in sql
            )

            # Re-populate settled_covered to explain & count VM steps for BOTH queries.
            raw = sqlite3.connect(str(db_path))
            try:
                raw.execute("BEGIN")
                raw.executemany(
                    "INSERT INTO daily_indicator_settled_covered (type, session_date, scope_key) "
                    "VALUES ('cn_stock', ?, 'scope:cn_stock:exchange')",
                    [((base + timedelta(days=i)).isoformat(),) for i in range(settled_n)],
                )
                raw.commit()

                plans = _explain_all(raw, [cov_stmt, fb_stmt])
                _assert_has_plan(
                    plans,
                    r"SEARCH daily_indicator_settled_covered USING PRIMARY KEY \(type=\?\)",
                    label="latest_covered_date primary PK prefix",
                )
                _assert_has_plan(
                    plans,
                    r"SEARCH daily_indicator_day_stats USING (INDEX|COVERING INDEX) "
                    r"ix_day_stats_settled \(type=\?\)",
                    label="latest_covered_date fallback partial index",
                )

                steps_cov = [0]
                raw.set_progress_handler(
                    lambda: (steps_cov.__setitem__(0, steps_cov[0] + 1), 0)[1], 1
                )
                got_cov = raw.execute(cov_stmt[0], cov_stmt[1]).fetchone()
                raw.set_progress_handler(None, 0)
                assert got_cov == (expected_settled.isoformat(), "scope:cn_stock:exchange")

                steps_fb = [0]
                raw.set_progress_handler(
                    lambda: (steps_fb.__setitem__(0, steps_fb[0] + 1), 0)[1], 1
                )
                got_fb = raw.execute(fb_stmt[0], fb_stmt[1]).fetchone()
                raw.set_progress_handler(None, 0)
                assert got_fb == (expected_settled.isoformat(),)

                return steps_cov[0], steps_fb[0]
            finally:
                raw.close()
        finally:
            await adb.dispose_analytics_engine()

    cov_10, fb_10 = await _seed_and_measure("db10.db", total_days=10, unsettled_recent=3)
    cov_500, fb_500 = await _seed_and_measure("db500.db", total_days=500, unsettled_recent=400)
    # Exact O(1) VM step parity independent of 500-day backlog & 400 unsettled dates!
    assert cov_500 == cov_10, f"covered VM steps differed: 10d={cov_10}, 500d={cov_500}"
    assert fb_500 == fb_10, f"fallback VM steps differed: 10d={fb_10}, 500d={fb_500}"


# ---- 4. refresh_settled_covered ---------------------------------------------


async def test_refresh_settled_covered_query_plans(tmp_path: Path):
    adb, db_path = await _make_adb(tmp_path)
    try:
        await _seed_day(adb, SESSION_T, 4)
        captured = _attach_sql_capture(adb)

        # Upsert/keep path (T >= cutoff) and delete-only path (T < cutoff).
        assert await refresh_settled_covered(SESSION_T, "cn_stock", cutoff=CUTOFF_OK, db=adb) is True
        assert (
            await refresh_settled_covered(
                SESSION_T, "cn_stock", cutoff=SESSION_T + timedelta(days=1), db=adb
            )
            is False
        )
        assert await refresh_settled_covered(SESSION_T, "cn_stock", cutoff=CUTOFF_OK, db=adb) is True

        raw = sqlite3.connect(str(db_path))
        try:
            plans = _explain_all(raw, captured)
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_day_stats USING PRIMARY KEY \(session_date=\? AND type=\?\)",
                label="refresh_settled_covered day_stats PK",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_runs USING (INDEX|COVERING INDEX) "
                r"sqlite_autoindex_daily_indicator_runs_1 \(session_date=\? AND scope_key=\?\)",
                label="refresh_settled_covered run unique lookup",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_settled_covered USING PRIMARY KEY \(type=\? AND session_date=\?\)",
                label="refresh_settled_covered delete PK",
            )
        finally:
            raw.close()
    finally:
        await adb.dispose_analytics_engine()


# ---- 5. Ledger list_runs (scoped & unscoped, before and after ANALYZE) ------


async def test_ledger_list_runs_scoped_and_unscoped_query_plans(tmp_path: Path):
    adb, db_path = await _make_adb(tmp_path)
    try:
        # Seed multiple dates so ANALYZE stats are realistic too.
        for offset in range(15):
            d = date(2026, 11, 25) + timedelta(days=offset)
            await _seed_day(adb, d, 2)
        captured = _attach_sql_capture(adb)

        admin = _make_principal("boss", "sid-boss", WRITE_SCOPE)
        alice = _make_principal("alice", "sid-alice", WRITE_SCOPE)

        async def _exercise_runs() -> None:
            await list_runs(
                admin, scope_key="scope:cn_stock:exchange", analytics_admins=["boss"], db=adb
            )
            await list_runs(
                alice, scope_key="scope:cn_stock:exchange", analytics_admins=["boss"], db=adb
            )
            await list_runs(admin, cutoff=CUTOFF_OK, analytics_admins=["boss"], db=adb)
            await list_runs(alice, cutoff=CUTOFF_OK, analytics_admins=["boss"], db=adb)

        # Before ANALYZE
        await _exercise_runs()
        raw = sqlite3.connect(str(db_path))
        try:
            plans_pre = _explain_all(raw, captured)
            _assert_has_plan(
                plans_pre,
                r"SEARCH daily_indicator_runs USING (INDEX|COVERING INDEX) "
                r"ix_daily_indicator_runs_scope_status_date \(scope_key=\?\)",
                label="list_runs scoped (pre-ANALYZE)",
            )
            _assert_has_plan(
                plans_pre,
                r"SEARCH daily_indicator_runs USING (INDEX|COVERING INDEX) "
                r"sqlite_autoindex_daily_indicator_runs_1 \(session_date>\?\)",
                label="list_runs unscoped session_date >= cutoff (pre-ANALYZE)",
            )

            # After ANALYZE: scoped query MUST still hit ix_daily_indicator_runs_scope_status_date!
            raw.execute("ANALYZE")
            raw.commit()
            captured.clear()
            await _exercise_runs()
            plans_post = _explain_all(raw, captured)
            _assert_has_plan(
                plans_post,
                r"SEARCH daily_indicator_runs USING (INDEX|COVERING INDEX) "
                r"ix_daily_indicator_runs_scope_status_date \(scope_key=\?\)",
                label="list_runs scoped (post-ANALYZE)",
            )
            _assert_has_plan(
                plans_post,
                r"SEARCH daily_indicator_runs USING (INDEX|COVERING INDEX) "
                r"sqlite_autoindex_daily_indicator_runs_1 \(session_date>\?\)",
                label="list_runs unscoped session_date >= cutoff (post-ANALYZE)",
            )
        finally:
            raw.close()
    finally:
        await adb.dispose_analytics_engine()


# ---- 6. Retry candidates & intent claim -------------------------------------


async def test_retry_candidates_and_intent_claim_query_plans(tmp_path: Path):
    adb, db_path = await _make_adb(tmp_path)
    try:
        # Seed a provisional (unreconciled) run on SESSION_T so both reconcile & verify qualify at 18:05.
        rid = await _seed_day(adb, SESSION_T, 4, pre_verify=True)
        captured = _attach_sql_capture(adb)

        t_ver = datetime(2026, 12, 14, 18, 5, 0, tzinfo=CN_TZ)
        cands = await retry_candidates(t_ver, db=adb)
        assert {(c.scope_key, c.kind) for c in cands} == {
            ("scope:cn_stock:exchange", "reconcile"),
            ("scope:cn_stock:exchange", "verify"),
        }

        intent_obj = await create_intent(
            rid,
            SESSION_T,
            "scope:cn_stock:exchange",
            "reconcile",
            21,
            "fp21212121212121",
            t_ver,
            db=adb,
        )
        assert intent_obj is not None
        dtok = await mark_dispatching(intent_obj.intent_id, t_ver, db=adb)
        assert dtok is not None
        origin = IntentOrigin(
            intent_id=intent_obj.intent_id,
            dispatch_token=dtok,
            job_id=21,
            job_fingerprint="fp21212121212121",
            session_date=SESSION_T,
            scope_key="scope:cn_stock:exchange",
            kind="reconcile",
        )
        acq = await acquire_run(
            SESSION_T,
            "scope:cn_stock:exchange",
            "cn",
            t_ver,
            datetime(2026, 12, 15, 0, 0, 0, tzinfo=CN_TZ),
            3600,
            job_id=21,
            job_fingerprint="fp21212121212121",
            intent=origin,
            cutoff=CUTOFF_OK,
            db=adb,
        )
        assert acq.outcome == "acquired"
        await recover_intents(t_ver, db=adb)
        await expire_intents(t_ver, db=adb)

        raw = sqlite3.connect(str(db_path))
        try:
            plans = _explain_all(raw, captured)
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_runs USING (INDEX|COVERING INDEX) "
                r"sqlite_autoindex_daily_indicator_runs_1 \(session_date=\?\)",
                label="retry_candidates runs by session_date",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_run_members USING PRIMARY KEY \(run_id=\?",
                label="retry_candidates verify roster check",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicators USING PRIMARY KEY \(session_date=\?",
                label="retry_candidates unverified indicator lookup",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_retry_intents USING INTEGER PRIMARY KEY \(rowid=\?\)",
                label="claim_intent / mark_dispatching by intent_id PK",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_retry_intents USING (INDEX|COVERING INDEX) "
                r"ix_retry_intents_state_date \(state=\?",
                label="recover_intents / expire_intents by (state, session_date)",
            )
        finally:
            raw.close()
    finally:
        await adb.dispose_analytics_engine()


# ---- 7. Five-table prune batches + per-batch commit invariant ---------------


async def test_five_table_prune_batches_query_plans_and_per_batch_commit_invariant(
    tmp_path: Path,
):
    adb, db_path = await _make_adb(tmp_path)
    try:
        cutoff = date(2026, 9, 15)
        d_prev = date(2026, 9, 10)  # protected by active lease so latest_covered_date stays d_prev
        d_exp = date(2026, 9, 12)  # < cutoff, > 500 rows across indicators, members, intents!
        d_keep = date(2026, 9, 15)  # == cutoff (retained)

        await _seed_day(adb, d_prev, 5, n_intents=1)
        await _seed_day(adb, d_exp, 620, n_intents=520)
        await _seed_day(adb, d_keep, 5, n_intents=1)

        # Protect d_prev with an active lease on a second scope so d_exp is pruned while d_prev remains.
        now_ref = datetime(2026, 12, 14, 16, 0, 0, tzinfo=CN_TZ)
        async with adb.analytics_session() as s:
            s.add(
                DailyIndicatorRun(
                    session_date=d_prev,
                    scope_key="code:cn_stock:600000.SH",
                    venue="cn",
                    status="running",
                    attempts=1,
                    reconcile_runs=0,
                    verify_runs=0,
                    run_token="active-lease-prev",
                    lease_until=(now_ref + timedelta(seconds=60)).astimezone(UTC).replace(tzinfo=None),
                    roster_state="none",
                    adjustment="qfq",
                    calculator_version=CALC_VERSION,
                )
            )
            await s.commit()

        # Also temporarily clear d_keep's settled_covered so d_exp is the MAX settled_covered date
        # before prune begins, proving d_exp exits latest_covered_date immediately on batch 1!
        async with adb.analytics_session() as s:
            await s.execute(
                update(DailyIndicatorDayStats)
                .where(DailyIndicatorDayStats.session_date == d_keep)
                .values(provisional_rows=1, reconciled_rows=4)
            )
            await s.execute(
                text(
                    "DELETE FROM daily_indicator_settled_covered WHERE session_date = :d"
                ),
                {"d": d_keep.isoformat()},
            )
            await s.commit()
        assert (await latest_covered_date("cn_stock", db=adb)).session_date == d_exp

        captured = _attach_sql_capture(adb)
        batch_stages: list[str] = []

        async def _assert_batch_invariant(d: date, stage: str, _batch_num: int) -> None:
            if d != d_exp:
                return
            batch_stages.append(stage)
            # Invariant after EVERY committed prune batch (verified from an independent
            # reader connection so test-assertion SQL is not mixed into captured CRUD SQL):
            # d_exp has 0 rows in settled_covered AND 0 rows in day_stats, and is never latest!
            ext = sqlite3.connect(str(db_path))
            try:
                sc_cnt = ext.execute(
                    "SELECT COUNT(*) FROM daily_indicator_settled_covered WHERE session_date = ?",
                    (d_exp.isoformat(),),
                ).fetchone()[0]
                ds_cnt = ext.execute(
                    "SELECT COUNT(*) FROM daily_indicator_day_stats WHERE session_date = ?",
                    (d_exp.isoformat(),),
                ).fetchone()[0]
            finally:
                ext.close()
            assert sc_cnt == 0, f"settled_covered non-zero after stage {stage}"
            assert ds_cnt == 0, f"day_stats non-zero after stage {stage}"
            lcd = await latest_covered_date("cn_stock", db=adb)
            assert lcd.session_date == d_prev, f"d_exp leaked into latest after {stage}: {lcd}"

        res = await prune_expired(
            cutoff,
            budget_s=30.0,
            now=now_ref,
            on_batch_committed=_assert_batch_invariant,
            db=adb,
        )
        assert res.budget_exhausted is False
        assert res.dates_pruned == (d_exp,)
        assert res.dates_skipped_active_lease == (d_prev,)
        assert res.deleted_indicators == 620
        assert res.deleted_run_members == 620
        assert res.deleted_retry_intents == 520
        assert res.deleted_runs == 1
        # Confirm every table's batch stage ran and passed the invariant!
        assert batch_stages == [
            "first_batch",
            "daily_indicators",
            "daily_indicator_run_members",
            "daily_indicator_run_members",
            "daily_indicator_retry_intents",
            "daily_indicator_retry_intents",
            "daily_indicator_runs",
        ]

        # Re-seed minimal rows so EXPLAIN QUERY PLAN runs cleanly against non-empty schema.
        raw = sqlite3.connect(str(db_path))
        try:
            plans = _explain_all(raw, captured)
            # Active-lease check inside BEGIN IMMEDIATE
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_runs USING (INDEX|COVERING INDEX) "
                r"(ix_daily_indicator_runs_status_lease|sqlite_autoindex_daily_indicator_runs_1)",
                label="prune active-lease check",
            )
            # Table 1: daily_indicator_settled_covered (PK)
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_settled_covered USING PRIMARY KEY \(type=\? AND session_date",
                label="prune settled_covered PK",
            )
            # Table 2: daily_indicator_day_stats (PK)
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_day_stats USING PRIMARY KEY \(session_date",
                label="prune day_stats PK",
            )
            # Table 3: daily_indicators (PK select + PK/covering-index batch delete)
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicators USING PRIMARY KEY \(session_date=\?\)",
                label="prune daily_indicators PK batch select",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicators USING "
                r"(PRIMARY KEY \(session_date=\? AND type=\? AND code=\?\)|"
                r"COVERING INDEX ix_daily_indicators_type_code_date \(type=\? AND code=\? AND session_date=\?\))",
                label="prune daily_indicators batch delete",
            )
            # Table 4: daily_indicator_run_members (PK)
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_run_members USING PRIMARY KEY \(run_id=\? AND type=\? AND code=\?\)",
                label="prune run_members PK batch delete",
            )
            # Table 5a: daily_indicator_retry_intents (state+date index + intent_id PK)
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_retry_intents USING (INDEX|COVERING INDEX) "
                r"ix_retry_intents_state_date \(state=\? AND session_date=\?\)",
                label="prune retry_intents select via ix_retry_intents_state_date",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_retry_intents USING INTEGER PRIMARY KEY \(rowid=\?\)",
                label="prune retry_intents delete via PK",
            )
            # Table 5b: daily_indicator_runs (unique date index + run_id PK)
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_runs USING (INDEX|COVERING INDEX) "
                r"sqlite_autoindex_daily_indicator_runs_1 \(session_date=\?\)",
                label="prune runs select via date index",
            )
            _assert_has_plan(
                plans,
                r"SEARCH daily_indicator_runs USING INTEGER PRIMARY KEY \(rowid=\?\)",
                label="prune runs delete via PK",
            )
        finally:
            raw.close()

        # Retained date d_keep (== cutoff) was untouched across all tables.
        async with adb.analytics_session() as s:
            assert (
                await s.execute(
                    select(func.count())
                    .select_from(DailyIndicator)
                    .where(DailyIndicator.session_date == d_keep)
                )
            ).scalar_one() == 5
            assert (
                await s.execute(
                    select(func.count())
                    .select_from(DailyIndicatorRunMember)
                )
            ).scalar_one() == 10  # d_prev (5) + d_keep (5)
    finally:
        await adb.dispose_analytics_engine()
