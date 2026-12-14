"""End-to-end tests for the daily indicator read-only REST API (Task 6.3).

Covers every requirement in ``openspec/changes/daily-indicator-snapshots/``
``tasks.md`` §6.3 and ``specs/indicator-query-api/spec.md``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import sqlite3
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import anyio
import httpx
import jwt
import pytest
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.api.auth as auth_api
import app.api.indicators as indicators_api
from app.core.analytics_db import AnalyticsDatabase, get_analytics_db
from app.core.auth import decode_token
from app.core.config import get_settings, sqlite_url_to_path
from app.core.database import async_session, get_db, init_db
from app.crud.daily_indicator import (
    RosterMember,
    acquire_run,
    append_roster_batch,
    begin_roster,
    compute_roster_hash,
    finish_run,
    prune_expired,
    publish_roster,
    record_non_session,
    sanitize_error,
    upsert_indicators,
)
from app.crud.pat import create_pat, revoke_pat
from app.crud.user import create_user, get_user_by_username
from app.main import app
from app.models.analytics import (
    DailyIndicator,
    DailyIndicatorDayStats,
    DailyIndicatorRun,
    DailyIndicatorSettledCovered,
)
from app.models.instrument import Group, InstrumentType
from app.models.pat import PersonalAccessToken
from app.models.user import User
from app.services.indicators_snapshot import CALC_VERSION, ComputedIndicatorRow

CN_TZ = ZoneInfo("Asia/Shanghai")
TUE = date(2026, 12, 15)
WED = date(2026, 12, 16)
THU = date(2026, 12, 17)
CUTOFF_OK = date(2026, 9, 1)


def _sqlite_url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path.as_posix()}"


async def _make_adb(
    tmp_path: Path,
    name: str = "analytics.db",
    *,
    pool_size: int = 5,
    max_overflow: int = 10,
    retry_cooldown_s: float = 30.0,
    clock=time.monotonic,
    init: bool = True,
) -> tuple[AnalyticsDatabase, Path]:
    db_path = tmp_path / name
    adb = AnalyticsDatabase(
        analytics_url=_sqlite_url(db_path),
        primary_url=_sqlite_url(tmp_path / "other_primary.db"),
        rate_limit_db_path=str(tmp_path / "other_rate.db"),
        pool_size=pool_size,
        max_overflow=max_overflow,
        retry_cooldown_s=retry_cooldown_s,
        clock=clock,
    )
    if init:
        assert await adb.init_analytics_db() is True
    return adb, db_path


def _make_row(
    code: str,
    *,
    session_date: date = TUE,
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
        db=adb,
    )


async def _seed_settled_day(
    adb: AnalyticsDatabase,
    d: date,
    rows: list[ComputedIndicatorRow],
    *,
    inst_type: str = "cn_stock",
    scope_source: str = "exchange",
    excluded_bse: int | None = None,
    excluded_non_etf: int | None = None,
    cutoff: date = CUTOFF_OK,
) -> tuple[int, str]:
    t_ver = datetime(d.year, d.month, d.day, 18, 5, 0, tzinfo=CN_TZ)
    w_end = datetime(d.year, d.month, d.day, 23, 59, 0, tzinfo=CN_TZ)
    scope_key = f"scope:{inst_type}:{scope_source}"
    acq = await acquire_run(
        d, scope_key, "cn", t_ver, w_end, 3600, cutoff=cutoff, db=adb
    )
    assert acq.run_id and acq.run_token
    members = [
        RosterMember(inst_type, r.code, "SSE" if r.code.endswith(".SH") else "SZSE")
        for r in rows
    ]
    await _publish_roster(adb, acq.run_id, acq.run_token, members, t_ver, cutoff=cutoff)
    if rows:
        await upsert_indicators(
            acq.run_id, acq.run_token, rows, t_ver, cutoff=cutoff, db=adb
        )
    await finish_run(
        acq.run_id,
        acq.run_token,
        t_ver + timedelta(seconds=5),
        excluded_bse=excluded_bse,
        excluded_non_etf=excluded_non_etf,
        cutoff=cutoff,
        db=adb,
    )
    return acq.run_id, acq.run_token


async def _ensure_user(username: str, password: str = "pw12345678") -> User:
    async with async_session() as s:
        u = await get_user_by_username(s, username)
        if u is None:
            u = await create_user(s, username, password)
        return u


async def _login_headers(ac: httpx.AsyncClient, username: str, password: str = "pw12345678") -> dict[str, str]:
    resp = await ac.post(
        "/api/v1/auth/login",
        data={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    )


@pytest.fixture(autouse=True)
async def _primary_db_ready(monkeypatch):
    """Initialize primary DB and pin deterministic wall clock & settings."""
    await init_db()
    monkeypatch.setattr(get_settings(), "analytics_admins", [])
    # Pin _utcnow so retention_cutoff(now) on unscoped /daily/runs never drifts
    # with wall-clock calendar time (fixes T-184 M1).
    pinned_now = datetime(2026, 12, 16, 16, 0, 0, tzinfo=CN_TZ).astimezone(UTC)
    monkeypatch.setattr(indicators_api, "_utcnow", lambda: pinned_now)
    yield
    app.dependency_overrides.clear()


# ---- 1. Auth (401, read PAT 200, no write endpoints) -----------------------


async def test_auth_401_read_pat_200_and_no_write_endpoints(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        user = await _ensure_user("ind_auth_user")
        t_ver = datetime(2026, 12, 15, 18, 5, 0, tzinfo=CN_TZ)
        await _seed_settled_day(
            adb,
            TUE,
            [_make_row("510300.SH", session_date=TUE, inst_type="etf", read_at=t_ver)],
            inst_type="etf",
        )

        async with async_session() as s:
            _p_read, read_pat = await create_pat(s, user.id, "ro-ind", scope="read")
            _p_write, write_pat = await create_pat(s, user.id, "rw-ind", scope="write")
            p_rev, rev_pat = await create_pat(s, user.id, "rev-ind", scope="read")
            await revoke_pat(s, user.id, p_rev.id)
            _p_exp, exp_pat = await create_pat(
                s,
                user.id,
                "exp-ind",
                scope="read",
                expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=5),
            )

        endpoints = [
            "/api/v1/indicators/daily/latest?type=etf",
            f"/api/v1/indicators/daily?type=etf&session_date={TUE.isoformat()}",
            "/api/v1/indicators/daily/etf/510300.SH/history",
            "/api/v1/indicators/daily/runs",
        ]
        async with _client() as ac:
            # Missing, revoked, and expired credentials -> 401 on all 4 endpoints.
            for url in endpoints:
                assert (await ac.get(url)).status_code == 401
                assert (
                    await ac.get(url, headers={"Authorization": f"Bearer {rev_pat}"})
                ).status_code == 401
                assert (
                    await ac.get(url, headers={"Authorization": f"Bearer {exp_pat}"})
                ).status_code == 401

            # Read PAT, write PAT, and JWT -> 200 on all 4 endpoints.
            jwt_hdrs = await _login_headers(ac, "ind_auth_user")
            for hdrs in (
                {"Authorization": f"Bearer {read_pat}"},
                {"Authorization": f"Bearer {write_pat}"},
                jwt_hdrs,
            ):
                for url in endpoints:
                    r = await ac.get(url, headers=hdrs)
                    assert r.status_code == 200, (url, r.text)

            # No write endpoints exist under /api/v1/indicators.
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                for path in (
                    "/api/v1/indicators/daily/latest",
                    "/api/v1/indicators/daily",
                    "/api/v1/indicators/daily/runs",
                    "/api/v1/indicators/daily/etf/510300.SH/history",
                ):
                    r = await ac.request(method, path, headers=jwt_hdrs)
                    assert r.status_code in (404, 405), (method, path, r.status_code)
    finally:
        await adb.dispose_analytics_engine()


# ---- 2. Defaults, offset rejected, 422 / 414 bounds ------------------------


async def test_defaults_offset_rejected_422_and_414_input_bounds(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        await _ensure_user("ind_bounds_user")
        t_ver = datetime(2026, 12, 15, 18, 5, 0, tzinfo=CN_TZ)
        etf_rows = [
            _make_row(f"{510000 + i:06d}.SH", session_date=TUE, inst_type="etf", read_at=t_ver)
            for i in range(205)
        ]
        await _seed_settled_day(adb, TUE, etf_rows, inst_type="etf")

        async with _client() as ac:
            hdrs = await _login_headers(ac, "ind_bounds_user")

            # Optional params default: type=etf only -> limit=200, next_cursor set, sorted by code ASC.
            r = await ac.get("/api/v1/indicators/daily/latest?type=etf", headers=hdrs)
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["type"] == "etf"
            assert body["limit"] == 200
            assert body["total"] == 205
            assert len(body["items"]) == 200
            assert body["next_cursor"] is not None
            assert body["items"][0]["code"] == "510000.SH"
            assert body["items"][-1]["code"] == "510199.SH"

            # offset is explicitly rejected (422) on all endpoints.
            for url in (
                "/api/v1/indicators/daily/latest?type=etf&offset=0",
                f"/api/v1/indicators/daily?type=etf&session_date={TUE.isoformat()}&offset=10",
                "/api/v1/indicators/daily/runs?offset=0",
                "/api/v1/indicators/daily/etf/510000.SH/history?offset=0",
            ):
                resp = await ac.get(url, headers=hdrs)
                assert resp.status_code == 422, (url, resp.text)
                assert resp.json()["detail"]["code"] == "offset_not_supported"

            # Missing required params, non-whitelisted sort/order/type, out-of-range limits/days.
            bad_422 = [
                "/api/v1/indicators/daily/latest",  # missing type
                "/api/v1/indicators/daily/latest?type=hk_stock",  # disabled venue
                "/api/v1/indicators/daily/latest?type=bogus",
                "/api/v1/indicators/daily/latest?type=etf&sort=close",
                "/api/v1/indicators/daily/latest?type=etf&sort=rsrs_beta",
                "/api/v1/indicators/daily/latest?type=etf&sort=rsrs_r2",
                "/api/v1/indicators/daily/latest?type=etf&order=up",
                "/api/v1/indicators/daily/latest?type=etf&limit=0",
                "/api/v1/indicators/daily/latest?type=etf&limit=1001",
                "/api/v1/indicators/daily/latest?type=etf&unknown=1",
                "/api/v1/indicators/daily/latest?type=etf&sort=code&sort=slope20",
                "/api/v1/indicators/daily?type=etf",  # missing session_date
                "/api/v1/indicators/daily?type=etf&session_date=2026-02-30",
                "/api/v1/indicators/daily/etf/510000.SH/history?days=0",
                "/api/v1/indicators/daily/etf/510000.SH/history?days=91",
                "/api/v1/indicators/daily/etf/000001' OR 1=1/history",
                f"/api/v1/indicators/daily/etf/{'A' * 33}/history",
                "/api/v1/indicators/daily/hk_stock/00700.HK/history",
                "/api/v1/indicators/daily/runs?limit=0",
                "/api/v1/indicators/daily/runs?limit=101",
                "/api/v1/indicators/daily/runs?scope_key=bad:cn_stock",
                "/api/v1/indicators/daily/runs?scope_key=scope:",
                f"/api/v1/indicators/daily/runs?scope_key=scope:{'a' * 60}",  # > 64 chars
                "/api/v1/indicators/daily/runs?scope_key=scope:cn_stock:exchange' OR 1=1",
            ]
            for url in bad_422:
                resp = await ac.get(url, headers=hdrs)
                assert resp.status_code == 422, (url, resp.status_code, resp.text)

            # codes: 201 codes -> 422; SQLi -> 422; trailing newline -> 422; 200 valid -> 200!
            codes_201 = ",".join(f"{510000 + i:06d}.SH" for i in range(201))
            assert (
                await ac.get(f"/api/v1/indicators/daily/latest?type=etf&codes={codes_201}", headers=hdrs)
            ).status_code == 422
            assert (
                await ac.get("/api/v1/indicators/daily/latest?type=etf&codes=000001' OR 1=1", headers=hdrs)
            ).status_code == 422
            assert (
                await ac.get("/api/v1/indicators/daily/latest?type=etf&codes=510000.SH%0A", headers=hdrs)
            ).status_code == 422
            codes_200 = ",".join(f"{510000 + i:06d}.SH" for i in range(200))
            r_200 = await ac.get(
                f"/api/v1/indicators/daily/latest?type=etf&codes={codes_200}", headers=hdrs
            )
            assert r_200.status_code == 200
            assert r_200.json()["total"] == 200

            # Query param count > 16 (17 params) -> 422.
            many_params = "&".join(["type=etf"] + [f"codes={510000 + i:06d}.SH" for i in range(16)])
            r_17 = await ac.get(f"/api/v1/indicators/daily/latest?{many_params}", headers=hdrs)
            assert r_17.status_code == 422
            assert r_17.json()["detail"]["code"] == "too_many_query_params"

            # Query string > 8 KiB (9 KiB) -> 414 (even before query param validation).
            huge_qs = "type=etf&codes=" + ("510000.SH," * 950)
            assert len(huge_qs.encode("utf-8")) > 8192
            r_414 = await ac.get(f"/api/v1/indicators/daily/latest?{huge_qs}", headers=hdrs)
            assert r_414.status_code == 414
            assert r_414.json()["detail"]["code"] == "query_string_too_long"
    finally:
        await adb.dispose_analytics_engine()


# ---- 3. Single SQLite snapshot isolation -----------------------------------


async def test_single_sqlite_snapshot_isolation_under_concurrent_write(tmp_path: Path, monkeypatch):
    adb, _ = await _make_adb(tmp_path)
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        await _ensure_user("ind_snap_user")
        t_ver = datetime(2026, 12, 15, 18, 5, 0, tzinfo=CN_TZ)
        w_end = datetime(2026, 12, 15, 23, 59, 0, tzinfo=CN_TZ)
        initial = [_make_row(f"{600000 + i:06d}.SH", session_date=TUE, read_at=t_ver) for i in range(10)]
        await _seed_settled_day(adb, TUE, initial)

        # Acquire a concurrent writer ready to commit 30 new rows mid-read.
        w_acq = await acquire_run(
            TUE, "codes:concurrent30", "cn", t_ver + timedelta(seconds=10), w_end, 3600,
            cutoff=CUTOFF_OK, db=adb,
        )
        assert w_acq.run_id and w_acq.run_token
        extra_30 = [
            _make_row(f"{600100 + i:06d}.SH", session_date=TUE, read_at=t_ver)
            for i in range(30)
        ]

        injected = [False]
        orig_analytics_session = adb.analytics_session

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _spying_session(*args, **kwargs):
            async with orig_analytics_session(*args, **kwargs) as sess:
                orig_exec = sess.execute

                async def _spy_exec(stmt, *a, **kw):
                    res = await orig_exec(stmt, *a, **kw)
                    if not injected[0] and "count(*)" in str(stmt).lower():
                        injected[0] = True
                        # Commit 30 rows on a separate connection AFTER total was read!
                        await upsert_indicators(
                            w_acq.run_id,
                            w_acq.run_token,
                            extra_30,
                            t_ver + timedelta(seconds=15),
                            cutoff=CUTOFF_OK,
                            db=adb,
                        )
                    return res

                sess.execute = _spy_exec  # type: ignore[method-assign]
                yield sess

        monkeypatch.setattr(adb, "analytics_session", _spying_session)

        async with _client() as ac:
            hdrs = await _login_headers(ac, "ind_snap_user")
            r1 = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock&limit=100", headers=hdrs)
            assert r1.status_code == 200, r1.text
            assert injected[0] is True
            b1 = r1.json()
            # Response reflects pre-commit snapshot consistently across revision/total/items.
            assert b1["total"] == 10
            assert len(b1["items"]) == 10
            assert b1["coverage"]["fresh"] == 10

            # Next fresh request sees all 40 rows & higher revision.
            r2 = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock&limit=100", headers=hdrs)
            assert r2.status_code == 200
            b2 = r2.json()
            assert b2["total"] == 40
            assert len(b2["items"]) == 40
            assert b2["revision"] > b1["revision"]
    finally:
        await adb.dispose_analytics_engine()


# ---- 4. 12,000-row full tail reachability ----------------------------------


async def test_12000_rows_full_tail_reachability_via_cursor(tmp_path: Path):
    adb, db_path = await _make_adb(tmp_path)
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        await _ensure_user("ind_12k_user")
        t_iso = TUE.isoformat()
        read_iso = "2026-12-15 10:05:00"
        # Seed 12,000 verified rows directly into analytics SQLite for fast setup.
        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute("BEGIN IMMEDIATE")
            raw.executemany(
                "INSERT INTO daily_indicators "
                "(session_date, type, code, last_bar_date, is_fresh, finality, bar_fp, read_at, "
                "bars_count, gapped, source, calc_version, close, amount_20d_med, "
                "slope20, slope26, eff25, rsrs_z40, rsrs_z120) "
                "VALUES (?, 'cn_stock', ?, ?, 1, 2, 'aaaaaaaaaaaaaaaa', ?, "
                "160, 0, 'tickflow', 1, 10.0, 100000000.0, ?, 0.2, 0.3, 0.4, 0.5)",
                [(t_iso, f"{600000 + i:06d}.SH", t_iso, read_iso, float(i) / 1000.0) for i in range(12_000)],
            )
            raw.execute(
                "INSERT INTO daily_indicator_day_stats "
                "(session_date, type, rows, provisional_rows, reconciled_rows) "
                "VALUES (?, 'cn_stock', 12000, 0, 12000)",
                (t_iso,),
            )
            raw.execute(
                "INSERT INTO daily_indicator_runs "
                "(session_date, scope_key, venue, status, expected, fresh, stale, missing, "
                "provisional, reconciled, verified, written, attempts, reconcile_runs, verify_runs, "
                "roster_state, adjustment, calculator_version) "
                "VALUES (?, 'scope:cn_stock:exchange', 'cn', 'complete', 12000, 12000, 0, 0, "
                "0, 12000, 12000, 12000, 1, 0, 0, 'ready', 'qfq', 1)",
                (t_iso,),
            )
            raw.execute(
                "INSERT INTO daily_indicator_settled_covered (type, session_date, scope_key) "
                "VALUES ('cn_stock', ?, 'scope:cn_stock:exchange')",
                (t_iso,),
            )
            raw.execute(
                "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('snapshot_revision', 10)"
            )
            raw.commit()
        finally:
            raw.close()

        async with _client() as ac:
            hdrs = await _login_headers(ac, "ind_12k_user")
            seen_codes: list[str] = []
            cursor: str | None = None
            pages = 0
            while True:
                params = {"type": "cn_stock", "limit": 1000, "sort": "code", "order": "asc"}
                if cursor is not None:
                    params["cursor"] = cursor
                r = await ac.get("/api/v1/indicators/daily/latest", params=params, headers=hdrs)
                assert r.status_code == 200, r.text
                body = r.json()
                pages += 1
                assert body["total"] == 12_000
                assert body["revision"] == 10
                seen_codes.extend(it["code"] for it in body["items"])
                cursor = body["next_cursor"]
                if cursor is None:
                    break
                assert pages < 20

            assert pages == 12
            assert len(seen_codes) == 12_000
            assert len(set(seen_codes)) == 12_000
            assert seen_codes == [f"{600000 + i:06d}.SH" for i in range(12_000)]
    finally:
        await adb.dispose_analytics_engine()


# ---- 5. Cursor shape binding, tamper, 409, midnight rollover (200) ---------


async def test_cursor_shape_binding_tamper_409_and_midnight_no_write_200(
    tmp_path: Path, monkeypatch
):
    adb, _ = await _make_adb(tmp_path)
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        await _ensure_user("ind_cur_user")
        # Seed date T_boundary that equals retention cutoff on day 1 and is (cutoff - 1) after midnight!
        t_boundary = date(2026, 9, 16)
        t_ver = datetime(2026, 9, 16, 18, 5, 0, tzinfo=CN_TZ)
        rows = [
            _make_row(
                f"{600000 + i:06d}.SH",
                session_date=t_boundary,
                read_at=t_ver,
                slope20=0.9 - i * 0.05,
            )
            for i in range(9)
        ]
        await _seed_settled_day(adb, t_boundary, rows, cutoff=date(2026, 1, 1))

        # Start clock at 2026-12-15 23:59:50 CST (cutoff with 90d = 2026-09-16 == t_boundary).
        wall_now = [datetime(2026, 12, 15, 23, 59, 50, tzinfo=CN_TZ).astimezone(UTC)]
        monkeypatch.setattr(indicators_api, "_utcnow", lambda: wall_now[0])

        async with _client() as ac:
            hdrs = await _login_headers(ac, "ind_cur_user")
            p1 = await ac.get(
                "/api/v1/indicators/daily/latest",
                params={"type": "cn_stock", "sort": "slope20", "order": "desc", "limit": 3},
                headers=hdrs,
            )
            assert p1.status_code == 200, p1.text
            b1 = p1.json()
            cur1 = b1["next_cursor"]
            assert cur1 is not None
            assert b1["session_date"] == t_boundary.isoformat()

            # Cursor shape mismatch -> 422 cursor_mismatch for EVERY bound field.
            for bad_params in (
                {"type": "cn_stock", "sort": "eff25", "order": "desc", "limit": 3, "cursor": cur1},
                {"type": "cn_stock", "sort": "slope20", "order": "asc", "limit": 3, "cursor": cur1},
                {"type": "cn_stock", "sort": "slope20", "order": "desc", "fresh_only": "false", "limit": 3, "cursor": cur1},
                {"type": "etf", "sort": "slope20", "order": "desc", "limit": 3, "cursor": cur1},
                {"type": "cn_stock", "sort": "slope20", "order": "desc", "codes": "600000.SH", "limit": 3, "cursor": cur1},
            ):
                r_mis = await ac.get("/api/v1/indicators/daily/latest", params=bad_params, headers=hdrs)
                assert r_mis.status_code == 422, (bad_params, r_mis.text)
                assert r_mis.json()["detail"]["code"] == "cursor_mismatch"

            # Explicit /daily with wrong session_date -> 422 cursor_mismatch.
            r_dmis = await ac.get(
                "/api/v1/indicators/daily",
                params={
                    "type": "cn_stock",
                    "session_date": WED.isoformat(),
                    "sort": "slope20",
                    "order": "desc",
                    "limit": 3,
                    "cursor": cur1,
                },
                headers=hdrs,
            )
            assert r_dmis.status_code == 422
            assert r_dmis.json()["detail"]["code"] == "cursor_mismatch"

            # Tampered cursor payload, malformed base64url chars (e.g. '!!!!'),
            # non-canonical padding/bits, bad sig, > 1 KiB -> 422 cursor_invalid.
            b64_body, b64_sig = cur1.split(".")
            pad = "=" * (-len(b64_body) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(b64_body + pad).decode("utf-8"))
            decoded["r"] = decoded["r"] + 1
            tampered_body = base64.urlsafe_b64encode(
                json.dumps(decoded, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).rstrip(b"=").decode("ascii")
            # Flip unused trailing bit in last char of 43-char SHA256 base64url sig (32 bytes -> 43 chars, 2 unused bits).
            b64_alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
            last_idx = b64_alphabet.index(b64_sig[-1])
            non_canonical_sig = b64_sig[:-1] + b64_alphabet[last_idx ^ 1]
            for bad_cur in (
                f"{tampered_body}.{b64_sig}",
                cur1 + "!!!!",
                f"{b64_body}!!!!.{b64_sig}",
                cur1 + "==",
                cur1 + " ",
                f"{b64_body}.{non_canonical_sig}",
                cur1[:-3] + "AAA",
                "not-a-cursor",
                "",
                "a" * 1025,
            ):
                r_inv = await ac.get(
                    "/api/v1/indicators/daily/latest",
                    params={"type": "cn_stock", "sort": "slope20", "order": "desc", "limit": 3, "cursor": bad_cur},
                    headers=hdrs,
                )
                assert r_inv.status_code == 422, (bad_cur[:30], r_inv.text)
                assert r_inv.json()["detail"]["code"] == "cursor_invalid"

            # Happy-path cursor continuation on explicit GET /daily?session_date=...
            daily_codes: list[str] = []
            d_cur: str | None = None
            d_pages = 0
            while True:
                d_params: dict[str, object] = {
                    "type": "cn_stock",
                    "session_date": t_boundary.isoformat(),
                    "sort": "slope20",
                    "order": "desc",
                    "limit": 3,
                }
                if d_cur is not None:
                    d_params["cursor"] = d_cur
                dr = await ac.get("/api/v1/indicators/daily", params=d_params, headers=hdrs)
                assert dr.status_code == 200, dr.text
                db_body = dr.json()
                assert db_body["session_date"] == t_boundary.isoformat()
                d_pages += 1
                daily_codes.extend(it["code"] for it in db_body["items"])
                d_cur = db_body["next_cursor"]
                if d_cur is None:
                    break
            assert d_pages == 3
            assert daily_codes == [f"{600000 + i:06d}.SH" for i in range(9)]

            # Midnight rollover WITHOUT writes (t_boundary is now cutoff - 1 day!) -> 200 same snapshot!
            wall_now[0] = datetime(2026, 12, 16, 0, 0, 10, tzinfo=CN_TZ).astimezone(UTC)
            p2 = await ac.get(
                "/api/v1/indicators/daily/latest",
                params={"type": "cn_stock", "sort": "slope20", "order": "desc", "limit": 3, "cursor": cur1},
                headers=hdrs,
            )
            assert p2.status_code == 200, p2.text
            b2 = p2.json()
            assert b2["revision"] == b1["revision"]
            assert b2["session_date"] == t_boundary.isoformat()
            assert [it["code"] for it in b2["items"]] == ["600003.SH", "600004.SH", "600005.SH"]
            cur2 = b2["next_cursor"]
            assert cur2 is not None

            # 1) Ledger-only change (non_session record bumps snapshot_revision) -> 409 snapshot_changed!
            await record_non_session(
                date(2026, 12, 13), "scope:etf:catalogue", "cn",
                datetime(2026, 12, 13, 15, 40, tzinfo=CN_TZ), cutoff=date(2026, 1, 1), db=adb,
            )
            r_409_ledger = await ac.get(
                "/api/v1/indicators/daily/latest",
                params={"type": "cn_stock", "sort": "slope20", "order": "desc", "limit": 3, "cursor": cur2},
                headers=hdrs,
            )
            assert r_409_ledger.status_code == 409
            assert r_409_ledger.json()["detail"]["code"] == "snapshot_changed"

            # 2) Prune batch deleting expired rows bumps revision -> 409 snapshot_changed!
            fresh_p1 = await ac.get(
                "/api/v1/indicators/daily/latest",
                params={"type": "cn_stock", "sort": "slope20", "order": "desc", "limit": 3},
                headers=hdrs,
            )
            assert fresh_p1.status_code == 200
            cur_before_prune = fresh_p1.json()["next_cursor"]
            assert cur_before_prune is not None
            pruned = await prune_expired(date(2026, 9, 17), budget_s=30.0, db=adb)
            assert pruned.batches_committed >= 1
            r_409_prune = await ac.get(
                "/api/v1/indicators/daily/latest",
                params={"type": "cn_stock", "sort": "slope20", "order": "desc", "limit": 3, "cursor": cur_before_prune},
                headers=hdrs,
            )
            assert r_409_prune.status_code == 409
            assert r_409_prune.json()["detail"]["code"] == "snapshot_changed"

            # 3) Day switch WITH writes (Tuesday -> Wednesday written) -> Tuesday cursor 409!
            t_tue = datetime(2026, 12, 15, 18, 5, tzinfo=CN_TZ)
            t_wed = datetime(2026, 12, 16, 18, 5, tzinfo=CN_TZ)
            await _seed_settled_day(
                adb, TUE,
                [_make_row(f"{600000 + i:06d}.SH", session_date=TUE, read_at=t_tue) for i in range(6)],
            )
            tue_p1 = await ac.get(
                "/api/v1/indicators/daily/latest",
                params={"type": "cn_stock", "limit": 2},
                headers=hdrs,
            )
            assert tue_p1.status_code == 200
            tue_cur = tue_p1.json()["next_cursor"]
            assert tue_cur is not None
            await _seed_settled_day(
                adb, WED,
                [_make_row(f"{600000 + i:06d}.SH", session_date=WED, read_at=t_wed) for i in range(6)],
            )
            r_409_day = await ac.get(
                "/api/v1/indicators/daily/latest",
                params={"type": "cn_stock", "limit": 2, "cursor": tue_cur},
                headers=hdrs,
            )
            assert r_409_day.status_code == 409
            assert r_409_day.json()["detail"]["code"] == "snapshot_changed"
    finally:
        await adb.dispose_analytics_engine()


# ---- 6. Keyset pagination boundaries (asc/desc/ties/NULL-tail/code) --------


async def test_keyset_pagination_asc_desc_ties_null_tail_and_code_parity(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        await _ensure_user("ind_keyset_user")
        t_ver = datetime(2026, 12, 15, 18, 5, tzinfo=CN_TZ)
        v_base = 0.5
        v_ulp = math.nextafter(v_base, math.inf)
        spec_rows: list[tuple[str, bool, float | None]] = [
            ("600001.SH", True, 0.9),
            ("600002.SH", True, v_ulp),
            ("600003.SH", True, v_base),
            ("600004.SH", True, v_base),
            ("600005.SH", True, v_base),
            ("600006.SH", True, v_base),
            ("600007.SH", True, 0.1),
            ("600008.SH", True, -0.25),
            ("600009.SH", False, 0.7),  # stale
            *[(f"{600010 + i:06d}.SH", True, None) for i in range(25)],  # 25 NULL tail rows
        ]
        await _seed_settled_day(
            adb,
            TUE,
            [
                _make_row(
                    c,
                    session_date=TUE,
                    is_fresh=fr,
                    last_bar_date=TUE if fr else date(2026, 12, 14),
                    read_at=t_ver if fr else None,
                    slope20=sl,
                )
                for c, fr, sl in spec_rows
            ],
        )

        async with _client() as ac:
            hdrs = await _login_headers(ac, "ind_keyset_user")
            for sort_col in ("slope20", "code"):
                for order in ("asc", "desc"):
                    for fresh_only in (True, False):
                        # Compare multi-page keyset traversal (limit=3) against single-shot full query!
                        full_r = await ac.get(
                            "/api/v1/indicators/daily/latest",
                            params={
                                "type": "cn_stock",
                                "sort": sort_col,
                                "order": order,
                                "fresh_only": str(fresh_only).lower(),
                                "limit": 1000,
                            },
                            headers=hdrs,
                        )
                        assert full_r.status_code == 200
                        full_items = full_r.json()["items"]
                        assert full_r.json()["next_cursor"] is None

                        paged_items: list[dict] = []
                        cursor: str | None = None
                        while True:
                            params = {
                                "type": "cn_stock",
                                "sort": sort_col,
                                "order": order,
                                "fresh_only": str(fresh_only).lower(),
                                "limit": 3,
                            }
                            if cursor is not None:
                                params["cursor"] = cursor
                            pr = await ac.get(
                                "/api/v1/indicators/daily/latest",
                                params=params,
                                headers=hdrs,
                            )
                            assert pr.status_code == 200, pr.text
                            pb = pr.json()
                            paged_items.extend(pb["items"])
                            cursor = pb["next_cursor"]
                            if cursor is None:
                                break

                        assert paged_items == full_items, (sort_col, order, fresh_only)

                        # Independent Python reference order check (not relying only on API full query).
                        pool = [(c, sl) for c, fr, sl in spec_rows if (fr or not fresh_only)]
                        if sort_col == "code":
                            expected_codes = sorted(
                                [c for c, _ in pool], reverse=(order == "desc")
                            )
                        else:
                            non_null = sorted(
                                [(c, sl) for c, sl in pool if sl is not None],
                                key=lambda x: (-x[1] if order == "desc" else x[1], x[0]),
                            )
                            nulls = sorted(c for c, sl in pool if sl is None)
                            expected_codes = [c for c, _ in non_null] + nulls
                        assert [it["code"] for it in paged_items] == expected_codes

                        # Verify forbidden internal/unexposed fields never leak.
                        for it in paged_items:
                            for forbidden in ("rsrs_beta", "rsrs_r2", "bar_fp", "read_at"):
                                assert forbidden not in it
    finally:
        await adb.dispose_analytics_engine()


# ---- 7. Settled date selection, priority, 60 runs, fault, empty filter -----


async def test_settled_date_priority_never_finalized_60_runs_fault_and_empty_filter(
    tmp_path: Path, monkeypatch
):
    adb, _ = await _make_adb(tmp_path)
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        await _ensure_user("ind_sel_user")
        # Clock: Wednesday 2026-12-16 16:00 CST (after 15:30 SETTLE_AT -> expected = WED).
        wall_now = [datetime(2026, 12, 16, 16, 0, 0, tzinfo=CN_TZ).astimezone(UTC)]
        monkeypatch.setattr(indicators_api, "_utcnow", lambda: wall_now[0])

        async with _client() as ac:
            hdrs = await _login_headers(ac, "ind_sel_user")

            # 1) Type never has data -> 200, stored_session_date=null, total=0, items=[].
            r_empty = await ac.get("/api/v1/indicators/daily/latest?type=etf", headers=hdrs)
            assert r_empty.status_code == 200
            b_empty = r_empty.json()
            assert b_empty["stored_session_date"] is None
            assert b_empty["session_date"] is None
            assert b_empty["expected_session_date"] == WED.isoformat()
            assert b_empty["total"] == 0 and b_empty["items"] == [] and b_empty["coverage"] is None

            # 2) Never-finalized date (only provisional rows, no complete/partial) -> skipped!
            t_pre = datetime(2026, 12, 16, 15, 43, tzinfo=CN_TZ)
            w_wed = datetime(2026, 12, 16, 23, 59, tzinfo=CN_TZ)
            acq_p = await acquire_run(WED, "scope:etf:catalogue", "cn", t_pre, w_wed, 3600, cutoff=CUTOFF_OK, db=adb)
            assert acq_p.run_id and acq_p.run_token
            await _publish_roster(adb, acq_p.run_id, acq_p.run_token, [RosterMember("etf", "510300.SH", "SSE")], t_pre)
            await upsert_indicators(
                acq_p.run_id, acq_p.run_token,
                [_make_row("510300.SH", session_date=WED, inst_type="etf", read_at=t_pre)],
                t_pre, cutoff=CUTOFF_OK, db=adb,
            )
            await finish_run(acq_p.run_id, acq_p.run_token, t_pre + timedelta(seconds=5), cutoff=CUTOFF_OK, db=adb)
            r_prov = await ac.get("/api/v1/indicators/daily/latest?type=etf", headers=hdrs)
            assert r_prov.status_code == 200
            assert r_prov.json()["stored_session_date"] is None
            assert r_prov.json()["items"] == []

            # 3) Full-scope priority + fault expected != stored:
            #    Tuesday complete for cn_stock; Wednesday full-scope failed + targeted code:* wrote 1 verified row.
            t_tue = datetime(2026, 12, 15, 18, 5, tzinfo=CN_TZ)
            t_wed = datetime(2026, 12, 16, 18, 5, tzinfo=CN_TZ)
            await _seed_settled_day(
                adb, TUE, [_make_row("600000.SH", session_date=TUE, read_at=t_tue)],
                excluded_bse=42,
            )
            # Wednesday full-scope failed:
            f_acq = await acquire_run(WED, "scope:cn_stock:exchange", "cn", t_wed, w_wed, 3600, cutoff=CUTOFF_OK, db=adb)
            assert f_acq.run_id and f_acq.run_token
            await finish_run(
                f_acq.run_id, f_acq.run_token, t_wed + timedelta(seconds=5),
                hard_error_code="source_not_final", cutoff=CUTOFF_OK, db=adb,
            )
            # Wednesday targeted code:* writes 1 verified row -> MUST NOT pose as full-market latest!
            c_acq = await acquire_run(WED, "code:cn_stock:600000.SH", "cn", t_wed, w_wed, 3600, cutoff=CUTOFF_OK, db=adb)
            assert c_acq.run_id and c_acq.run_token
            await _publish_roster(adb, c_acq.run_id, c_acq.run_token, [RosterMember("cn_stock", "600000.SH", "SSE")], t_wed)
            await upsert_indicators(
                c_acq.run_id, c_acq.run_token,
                [_make_row("600000.SH", session_date=WED, read_at=t_wed)],
                t_wed, cutoff=CUTOFF_OK, db=adb,
            )
            await finish_run(c_acq.run_id, c_acq.run_token, t_wed + timedelta(seconds=5), cutoff=CUTOFF_OK, db=adb)

            r_fault = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
            assert r_fault.status_code == 200
            bf = r_fault.json()
            assert bf["expected_session_date"] == WED.isoformat()
            assert bf["stored_session_date"] == TUE.isoformat()
            assert bf["session_date"] == TUE.isoformat()
            assert bf["coverage"]["scope_key"] == "scope:cn_stock:exchange"
            assert bf["coverage"]["excluded_bse"] == 42

            # Before SETTLE_AT (10:00 CST on Wed) -> expected_session_date is Tuesday!
            wall_now[0] = datetime(2026, 12, 16, 10, 0, 0, tzinfo=CN_TZ).astimezone(UTC)
            r_pre_settle = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
            assert r_pre_settle.json()["expected_session_date"] == TUE.isoformat()
            wall_now[0] = datetime(2026, 12, 16, 16, 0, 0, tzinfo=CN_TZ).astimezone(UTC)

            # 4) 60 other-status runs (failed/unreconciled) after TUE do not affect direct hit on TUE.
            async with adb.analytics_session() as s:
                for i in range(1, 61):
                    d_later = TUE + timedelta(days=i)
                    if d_later == WED:
                        continue
                    s.add(
                        DailyIndicatorRun(
                            session_date=d_later,
                            scope_key="scope:cn_stock:exchange",
                            venue="cn",
                            status="failed" if i % 2 == 0 else "unreconciled",
                            error_code="source_not_final" if i % 2 == 0 else None,
                            attempts=1,
                            reconcile_runs=0,
                            verify_runs=0,
                            roster_state="none",
                            adjustment="qfq",
                            calculator_version=CALC_VERSION,
                        )
                    )
                await s.commit()

            r_60 = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
            assert r_60.status_code == 200
            assert r_60.json()["stored_session_date"] == TUE.isoformat()

            # 5) Empty-filter coverage: codes=999999.SH still returns stored_session_date, revision, coverage!
            await _seed_settled_day(
                adb, TUE,
                [_make_row("510300.SH", session_date=TUE, inst_type="etf", read_at=t_tue)],
                inst_type="etf",
                excluded_non_etf=17,
            )
            r_nf = await ac.get(
                "/api/v1/indicators/daily/latest?type=etf&codes=999999.SH", headers=hdrs
            )
            assert r_nf.status_code == 200
            bnf = r_nf.json()
            assert bnf["items"] == [] and bnf["total"] == 0
            assert bnf["stored_session_date"] == TUE.isoformat()
            assert bnf["revision"] > 0
            assert bnf["coverage"] is not None
            assert bnf["coverage"]["excluded_non_etf"] == 17
            assert bnf["coverage"]["verified"] == 1
            assert bnf["coverage"]["provisional"] == 0
            assert bnf["coverage"]["reconciled"] == 0
    finally:
        await adb.dispose_analytics_engine()


# ---- 8. Mixed unreconciled fallback & targeted provisional revoke/restore --


async def test_mixed_unreconciled_fallback_and_targeted_provisional_revoke_restore(tmp_path: Path):
    # Part A: Fallback skips mixed unreconciled date (provisional_rows > 0) and picks Tuesday.
    adb_fb, _ = await _make_adb(tmp_path, name="fallback.db")
    app.dependency_overrides[get_analytics_db] = lambda: adb_fb
    try:
        await _ensure_user("ind_mix_user")
        t_tue_ver = datetime(2026, 12, 15, 18, 5, tzinfo=CN_TZ)
        t_wed_pre = datetime(2026, 12, 16, 15, 43, tzinfo=CN_TZ)
        t_wed_ver = datetime(2026, 12, 16, 18, 5, tzinfo=CN_TZ)
        w_tue = datetime(2026, 12, 15, 23, 59, tzinfo=CN_TZ)
        w_wed = datetime(2026, 12, 16, 23, 59, tzinfo=CN_TZ)

        # No full-scope complete/partial runs; only targeted runs!
        r_tue = await acquire_run(TUE, "codes:tue_settled", "cn", t_tue_ver, w_tue, 3600, cutoff=CUTOFF_OK, db=adb_fb)
        assert r_tue.run_id and r_tue.run_token
        await upsert_indicators(
            r_tue.run_id, r_tue.run_token,
            [_make_row(f"{600000 + i:06d}.SH", session_date=TUE, read_at=t_tue_ver) for i in range(5)],
            t_tue_ver, cutoff=CUTOFF_OK, db=adb_fb,
        )
        r_wed = await acquire_run(WED, "codes:wed_mixed", "cn", t_wed_pre, w_wed, 3600, cutoff=CUTOFF_OK, db=adb_fb)
        assert r_wed.run_id and r_wed.run_token
        wed_rows = (
            [_make_row(f"{600000 + i:06d}.SH", session_date=WED, read_at=t_wed_ver) for i in range(40)]
            + [_make_row(f"{600100 + i:06d}.SH", session_date=WED, read_at=t_wed_pre) for i in range(3)]
        )
        await upsert_indicators(r_wed.run_id, r_wed.run_token, wed_rows, t_wed_pre, cutoff=CUTOFF_OK, db=adb_fb)

        async with _client() as ac:
            hdrs = await _login_headers(ac, "ind_mix_user")
            res = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
            assert res.status_code == 200
            body = res.json()
            assert body["stored_session_date"] == TUE.isoformat()
            assert body["coverage"] is None
    finally:
        await adb_fb.dispose_analytics_engine()

    # Part B: Full-scope Wednesday complete -> targeted provisional row revokes settled_covered ->
    # latest falls back to Tuesday -> reconciling the row restores Wednesday!
    adb, _ = await _make_adb(tmp_path, name="revoke.db")
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        t_tue = datetime(2026, 12, 15, 18, 5, tzinfo=CN_TZ)
        t_wed = datetime(2026, 12, 16, 18, 5, tzinfo=CN_TZ)
        t_wed_p1 = datetime(2026, 12, 16, 15, 45, tzinfo=CN_TZ)
        t_wed_p2 = datetime(2026, 12, 16, 15, 56, tzinfo=CN_TZ)  # +660s >= 600s
        w_wed = datetime(2026, 12, 16, 23, 59, tzinfo=CN_TZ)

        await _seed_settled_day(adb, TUE, [_make_row("600000.SH", session_date=TUE, read_at=t_tue)])
        await _seed_settled_day(adb, WED, [_make_row("600000.SH", session_date=WED, read_at=t_wed)])

        async with _client() as ac:
            hdrs = await _login_headers(ac, "ind_mix_user")
            assert (
                await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
            ).json()["stored_session_date"] == WED.isoformat()

            # Targeted code:* run writes 1 fresh provisional row on Wednesday for missing code 600099.SH.
            targ = await acquire_run(
                WED, "code:cn_stock:600099.SH", "cn", t_wed_p1, w_wed, 3600, cutoff=CUTOFF_OK, db=adb
            )
            assert targ.run_id and targ.run_token
            await upsert_indicators(
                targ.run_id, targ.run_token,
                [_make_row("600099.SH", session_date=WED, read_at=t_wed_p1, bar_fp="bbbbbbbbbbbbbbbb")],
                t_wed_p1, cutoff=CUTOFF_OK, db=adb,
            )

            # Same transaction revoked Wednesday's settled_covered row -> latest returns Tuesday!
            async with adb.analytics_session() as s:
                sc_wed = (
                    await s.execute(
                        select(DailyIndicatorSettledCovered).where(
                            DailyIndicatorSettledCovered.type == "cn_stock",
                            DailyIndicatorSettledCovered.session_date == WED,
                        )
                    )
                ).scalar_one_or_none()
                assert sc_wed is None
            assert (
                await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
            ).json()["stored_session_date"] == TUE.isoformat()

            # Reconcile 600099.SH (+660s, identical bar_fp) in follow-up run -> provisional_rows=0 -> Wednesday restored!
            await finish_run(targ.run_id, targ.run_token, t_wed_p1 + timedelta(seconds=5), cutoff=CUTOFF_OK, db=adb)
            targ2 = await acquire_run(
                WED, "code:cn_stock:600099.SH", "cn", t_wed_p2, w_wed, 3600, cutoff=CUTOFF_OK, db=adb
            )
            assert targ2.run_id and targ2.run_token
            await upsert_indicators(
                targ2.run_id, targ2.run_token,
                [_make_row("600099.SH", session_date=WED, read_at=t_wed_p2, bar_fp="bbbbbbbbbbbbbbbb")],
                t_wed_p2, cutoff=CUTOFF_OK, db=adb,
            )
            assert (
                await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
            ).json()["stored_session_date"] == WED.isoformat()
    finally:
        await adb.dispose_analytics_engine()


# ---- 9. 500-day prune backlog VM step parity vs 10-day DB ------------------


async def test_500_day_prune_backlog_vm_step_parity_vs_10_day_db(tmp_path: Path):
    await _ensure_user("ind_500d_user")

    async def _run_and_measure(name: str, total_days: int, unsettled_recent: int) -> tuple[int, int]:
        adb, db_path = await _make_adb(tmp_path, name=name)
        app.dependency_overrides[get_analytics_db] = lambda: adb
        try:
            base = date(2025, 1, 1)
            settled_n = total_days - unsettled_recent
            expected_settled = base + timedelta(days=settled_n - 1)
            async with adb.analytics_session() as s:
                for i in range(total_days):
                    d = base + timedelta(days=i)
                    settled = i < settled_n
                    s.add(
                        DailyIndicatorDayStats(
                            session_date=d,
                            type="cn_stock",
                            rows=10,
                            provisional_rows=0 if settled else 3,
                            reconciled_rows=10 if settled else 7,
                        )
                    )
                    if settled:
                        s.add(
                            DailyIndicatorSettledCovered(
                                type="cn_stock",
                                session_date=d,
                                scope_key="scope:cn_stock:exchange",
                            )
                        )
                await s.commit()

            captured: list[tuple[str, object]] = []
            assert adb.engine is not None

            @event.listens_for(adb.engine.sync_engine, "before_cursor_execute")
            def _capture(_conn, _cur, stmt, params, _ctx, _em):
                captured.append((stmt, params))

            async with _client() as ac:
                hdrs = await _login_headers(ac, "ind_500d_user")
                r_cov = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
                assert r_cov.status_code == 200
                assert r_cov.json()["stored_session_date"] == expected_settled.isoformat()

                cov_sql = next(
                    (s, p) for s, p in captured if "daily_indicator_settled_covered" in s and "LIMIT" in s.upper()
                )
                captured.clear()

                # Remove settled_covered so the HTTP endpoint executes the fallback query.
                async with adb.analytics_session() as s:
                    await s.execute(text("DELETE FROM daily_indicator_settled_covered"))
                    await s.commit()
                captured.clear()

                r_fb = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
                assert r_fb.status_code == 200
                assert r_fb.json()["stored_session_date"] == expected_settled.isoformat()

                fb_sql = next(
                    (s, p) for s, p in captured if "daily_indicator_day_stats" in s and "ix_day_stats_settled" in s
                )

            # Re-add settled_covered to measure primary & fallback VM steps + EXPLAIN QUERY PLAN.
            raw = sqlite3.connect(str(db_path))
            try:
                raw.executemany(
                    "INSERT INTO daily_indicator_settled_covered (type, session_date, scope_key) VALUES ('cn_stock', ?, 'scope:cn_stock:exchange')",
                    [( (base + timedelta(days=i)).isoformat(),) for i in range(settled_n)],
                )
                raw.commit()

                plan_cov = " ".join(
                    str(row[-1]) for row in raw.execute(f"EXPLAIN QUERY PLAN {cov_sql[0]}", cov_sql[1]).fetchall()
                )
                plan_fb = " ".join(
                    str(row[-1]) for row in raw.execute(f"EXPLAIN QUERY PLAN {fb_sql[0]}", fb_sql[1]).fetchall()
                )
                assert "SEARCH" in plan_cov and "SCAN" not in plan_cov
                assert "SEARCH" in plan_fb and "ix_day_stats_settled" in plan_fb and "SCAN" not in plan_fb

                steps_cov = [0]
                raw.set_progress_handler(lambda: (steps_cov.__setitem__(0, steps_cov[0] + 1), 0)[1], 1)
                assert raw.execute(cov_sql[0], cov_sql[1]).fetchone()[0] == expected_settled.isoformat()
                raw.set_progress_handler(None, 0)

                steps_fb = [0]
                raw.set_progress_handler(lambda: (steps_fb.__setitem__(0, steps_fb[0] + 1), 0)[1], 1)
                assert raw.execute(fb_sql[0], fb_sql[1]).fetchone()[0] == expected_settled.isoformat()
                raw.set_progress_handler(None, 0)
                return steps_cov[0], steps_fb[0]
            finally:
                raw.close()
        finally:
            await adb.dispose_analytics_engine()

    cov_10, fb_10 = await _run_and_measure("db10.db", total_days=10, unsettled_recent=3)
    cov_500, fb_500 = await _run_and_measure("db500.db", total_days=500, unsettled_recent=400)
    assert cov_500 == cov_10, f"covered VM steps drifted: 10d={cov_10}, 500d={cov_500}"
    assert fb_500 == fb_10, f"fallback VM steps drifted: 10d={fb_10}, 500d={fb_500}"


# ---- 10. fresh_only=false stale vs provisional & history endpoint ----------


async def test_fresh_only_false_stale_vs_provisional_and_history_endpoint(tmp_path: Path):
    adb, _ = await _make_adb(tmp_path)
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        await _ensure_user("ind_hist_user")
        t_pre = datetime(2026, 12, 15, 15, 43, tzinfo=CN_TZ)
        w_tue = datetime(2026, 12, 15, 23, 59, tzinfo=CN_TZ)

        acq = await acquire_run(TUE, "scope:cn_stock:catalogue", "cn", t_pre, w_tue, 3600, cutoff=CUTOFF_OK, db=adb)
        assert acq.run_id and acq.run_token
        await upsert_indicators(
            acq.run_id,
            acq.run_token,
            [
                _make_row("600001.SH", session_date=TUE, is_fresh=False, last_bar_date=date(2026, 12, 11)),
                _make_row("600002.SH", session_date=TUE, is_fresh=True, read_at=t_pre),
            ],
            t_pre,
            cutoff=CUTOFF_OK,
            db=adb,
        )

        # Seed 63 stored days of history for 600050.SH (including stale days).
        base = date(2026, 9, 20)
        async with adb.analytics_session() as s:
            for i in range(63):
                d = base + timedelta(days=i)
                stale_day = i % 10 == 0
                s.add(
                    DailyIndicator(
                        session_date=d,
                        type="cn_stock",
                        code="600050.SH",
                        last_bar_date=d - timedelta(days=1) if stale_day else d,
                        is_fresh=not stale_day,
                        finality=0 if stale_day else 2,
                        bar_fp=None if stale_day else "cccccccccccccccc",
                        read_at=None
                        if stale_day
                        else datetime(d.year, d.month, d.day, 10, 5, tzinfo=UTC).replace(tzinfo=None),
                        bars_count=160,
                        gapped=False,
                        source="tickflow",
                        calc_version=CALC_VERSION,
                        close=10.0 + i,
                        amount_20d_med=1e8,
                        slope20=0.1,
                        slope26=0.2,
                        eff25=0.3,
                        rsrs_z40=0.4,
                        rsrs_z120=0.5,
                    )
                )
            await s.commit()

        async with _client() as ac:
            hdrs = await _login_headers(ac, "ind_hist_user")
            r = await ac.get(
                "/api/v1/indicators/daily",
                params={"type": "cn_stock", "session_date": TUE.isoformat(), "fresh_only": "false"},
                headers=hdrs,
            )
            assert r.status_code == 200
            by_code = {it["code"]: it for it in r.json()["items"]}
            # Stale row (is_fresh=False, finality=0) MUST have provisional=False!
            assert by_code["600001.SH"]["is_fresh"] is False
            assert by_code["600001.SH"]["finality"] == 0
            assert by_code["600001.SH"]["provisional"] is False
            # Fresh provisional row (is_fresh=True, finality=0) MUST have provisional=True!
            assert by_code["600002.SH"]["is_fresh"] is True
            assert by_code["600002.SH"]["finality"] == 0
            assert by_code["600002.SH"]["provisional"] is True

            # History: 63 stored rows when days=90 -> returns 63 ascending, including stale rows!
            rh = await ac.get("/api/v1/indicators/daily/cn_stock/600050.SH/history?days=90", headers=hdrs)
            assert rh.status_code == 200
            hist = rh.json()
            assert len(hist) == 63
            dates_returned = [date.fromisoformat(x["session_date"]) for x in hist]
            assert dates_returned == sorted(dates_returned)
            assert any(x["is_fresh"] is False and x["provisional"] is False for x in hist)
            assert all("bar_fp" not in x and "read_at" not in x for x in hist)

            # History for unknown code -> 200 [].
            rh0 = await ac.get("/api/v1/indicators/daily/cn_stock/999999.SH/history", headers=hdrs)
            assert rh0.status_code == 200 and rh0.json() == []
    finally:
        await adb.dispose_analytics_engine()


# ---- 11. Request-level 3s total budget (cumulative statements + pool) ------


async def test_request_3s_total_budget_cumulative_statements_and_pool_exhaustion(
    tmp_path: Path, monkeypatch
):
    await _ensure_user("ind_budget_user")

    # Part A: 4 statements each taking 1.0s -> 4th exceeds 3s total budget -> 503 query_budget_exceeded!
    adb, _ = await _make_adb(tmp_path, name="budget_stmt.db")
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        t_ver = datetime(2026, 12, 15, 18, 5, tzinfo=CN_TZ)
        await _seed_settled_day(adb, TUE, [_make_row("600000.SH", session_date=TUE, read_at=t_ver)])

        orig_sess = adb.analytics_session
        stmt_count = [0]

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _slow_session(*args, **kwargs):
            async with orig_sess(*args, **kwargs) as sess:
                orig_exec = sess.execute

                async def _slow_exec(stmt, *a, **kw):
                    sql = str(stmt).strip().upper()
                    if sql.startswith("SELECT"):
                        stmt_count[0] += 1
                        await asyncio.sleep(1.0)
                    return await orig_exec(stmt, *a, **kw)

                sess.execute = _slow_exec  # type: ignore[method-assign]
                yield sess

        monkeypatch.setattr(adb, "analytics_session", _slow_session)

        async with _client() as ac:
            hdrs = await _login_headers(ac, "ind_budget_user")
            t0 = time.monotonic()
            r = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
            elapsed = time.monotonic() - t0
            assert r.status_code == 503, r.text
            assert r.json()["detail"]["code"] == "query_budget_exceeded"
            assert stmt_count[0] >= 3
            assert elapsed < 3.6, f"exceeded 3s budget: {elapsed:.2f}s"
    finally:
        await adb.dispose_analytics_engine()

    # Part B: Analytics DB connection pool exhausted -> 503 query_budget_exceeded within <= 3s!
    adb_pool, _ = await _make_adb(tmp_path, name="budget_pool.db", pool_size=1, max_overflow=0)
    app.dependency_overrides[get_analytics_db] = lambda: adb_pool
    try:
        # Hold the single pooled connection open while request runs.
        held = asyncio.Event()
        release = asyncio.Event()

        async def _hold_pool_slot() -> None:
            async with adb_pool.analytics_session() as s:
                await s.execute(text("SELECT 1"))
                held.set()
                await release.wait()

        holder = asyncio.create_task(_hold_pool_slot())
        await held.wait()
        try:
            async with _client() as ac:
                hdrs = await _login_headers(ac, "ind_budget_user")
                t0 = time.monotonic()
                r = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
                elapsed = time.monotonic() - t0
                assert r.status_code == 503, r.text
                assert r.json()["detail"]["code"] == "query_budget_exceeded"
                assert elapsed < 3.6, f"pool timeout exceeded 3s budget: {elapsed:.2f}s"
        finally:
            release.set()
            await holder
    finally:
        await adb_pool.dispose_analytics_engine()


# ---- 12. PAT throttled vs last_used write under primary DB write lock ------


async def test_pat_throttled_vs_last_used_write_under_primary_db_write_lock(
    tmp_path: Path, monkeypatch
):
    adb, _ = await _make_adb(tmp_path)
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        user = await _ensure_user("ind_pat_lock_user")
        t_ver = datetime(2026, 12, 15, 18, 5, tzinfo=CN_TZ)
        await _seed_settled_day(adb, TUE, [_make_row("600000.SH", session_date=TUE, read_at=t_ver)])

        async with async_session() as s:
            pat_throttled, tok_throttled = await create_pat(s, user.id, "throttled", scope="read")
            pat_stale, tok_stale = await create_pat(s, user.id, "needs-write", scope="read")
            now_naive = datetime.now(UTC).replace(tzinfo=None)
            await s.execute(
                update(PersonalAccessToken)
                .where(PersonalAccessToken.id == pat_throttled.id)
                .values(last_used_at=now_naive - timedelta(seconds=5))
            )
            await s.execute(
                update(PersonalAccessToken)
                .where(PersonalAccessToken.id == pat_stale.id)
                .values(last_used_at=now_naive - timedelta(seconds=120))
            )
            await s.commit()

        analytics_opens = [0]
        orig_sess = adb.analytics_session

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _count_opens(*args, **kwargs):
            analytics_opens[0] += 1
            async with orig_sess(*args, **kwargs) as sess:
                yield sess

        monkeypatch.setattr(adb, "analytics_session", _count_opens)

        primary_path = sqlite_url_to_path(get_settings().database_url)
        assert primary_path is not None
        locker = sqlite3.connect(str(primary_path), isolation_level=None)
        try:
            locker.execute("BEGIN IMMEDIATE")

            async with _client() as ac:
                # 1) Throttled PAT (< 60s): does NOT write primary DB -> returns 200 fast!
                t0 = time.monotonic()
                r_ok = await ac.get(
                    "/api/v1/indicators/daily/latest?type=cn_stock",
                    headers={"Authorization": f"Bearer {tok_throttled}"},
                )
                assert r_ok.status_code == 200, r_ok.text
                assert time.monotonic() - t0 < indicators_api.REQUEST_BUDGET_S / 2
                assert analytics_opens[0] == 1

                # 2) Unthrottled PAT (> 60s, needs last_used_at write): blocked by primary lock ->
                #    returns 503 query_budget_exceeded within 3s, opens ZERO analytics DB sessions,
                #    and concurrent analytics scan writes succeed unimpeded!
                analytics_opens[0] = 0
                w_end = datetime(2026, 12, 16, 23, 59, tzinfo=CN_TZ)
                t_scan = datetime(2026, 12, 16, 18, 5, tzinfo=CN_TZ)

                async def _concurrent_scan_write() -> bool:
                    await asyncio.sleep(0.2)
                    scan = await acquire_run(
                        WED, "code:cn_stock:600000.SH", "cn", t_scan, w_end, 3600,
                        cutoff=CUTOFF_OK, db=adb,
                    )
                    assert scan.run_id and scan.run_token
                    res = await upsert_indicators(
                        scan.run_id, scan.run_token,
                        [_make_row("600000.SH", session_date=WED, read_at=t_scan)],
                        t_scan, cutoff=CUTOFF_OK, db=adb,
                    )
                    return res.written == 1

                t1 = time.monotonic()
                r_503, scan_ok = await asyncio.gather(
                    ac.get(
                        "/api/v1/indicators/daily/latest?type=cn_stock",
                        headers={"Authorization": f"Bearer {tok_stale}"},
                    ),
                    _concurrent_scan_write(),
                )
                elapsed = time.monotonic() - t1
                assert scan_ok is True
                assert r_503.status_code == 503, r_503.text
                assert r_503.json()["detail"]["code"] == "query_budget_exceeded"
                assert elapsed <= 3.15, f"auth lock wait exceeded 3s: {elapsed:.2f}s"
                # Only the concurrent scan write opened analytics sessions; the 503 auth path opened 0.
                assert analytics_opens[0] == 2  # acquire_run + upsert_indicators only
        finally:
            locker.execute("ROLLBACK")
            locker.close()

        # After lock release, unthrottled PAT succeeds cleanly (primary pool healthy).
        async with _client() as ac:
            r_after = await ac.get(
                "/api/v1/indicators/daily/latest?type=cn_stock",
                headers={"Authorization": f"Bearer {tok_stale}"},
            )
            assert r_after.status_code == 200
    finally:
        await adb.dispose_analytics_engine()


# ---- 13. Analytics DB 503 + throttled 30s recovery -------------------------


async def test_analytics_db_503_and_throttled_30s_recovery(tmp_path: Path):
    fake_now = [100.0]
    adb, db_path = await _make_adb(
        tmp_path,
        name="recover.db",
        retry_cooldown_s=30.0,
        clock=lambda: fake_now[0],
        init=False,
    )
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        await _ensure_user("ind_rec_user")
        # Create an incompatible future-version DB on disk -> init degrades to 503.
        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute("PRAGMA journal_mode=WAL")
            raw.execute("PRAGMA user_version=99")
            raw.commit()
        finally:
            raw.close()

        assert await adb.init_analytics_db() is False

        async with _client() as ac:
            hdrs = await _login_headers(ac, "ind_rec_user")
            # Request 1: degraded -> 503 analytics_incompatible.
            r1 = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
            assert r1.status_code == 503
            assert r1.json()["detail"]["code"] == "analytics_incompatible"

            # Fix the DB file on disk, but stay inside the 30s cooldown (t=115.0).
            raw = sqlite3.connect(str(db_path))
            try:
                raw.execute("PRAGMA user_version=0")
                raw.commit()
            finally:
                raw.close()

            fake_now[0] = 115.0
            r2 = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
            assert r2.status_code == 503  # still throttled!

            # Advance past 30s cooldown (t=131.0) -> automatic recovery -> 200!
            fake_now[0] = 131.0
            r3 = await ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
            assert r3.status_code == 200, r3.text
            assert r3.json()["stored_session_date"] is None
    finally:
        await adb.dispose_analytics_engine()


# ---- 14. Visibility, admin, group reuse, same-second user recreation, NULL -


async def test_runs_visibility_admin_identity_reuse_trigger_and_null_fail_closed(
    tmp_path: Path, monkeypatch
):
    adb, _ = await _make_adb(tmp_path)
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        boss = await _ensure_user("ind_boss")
        alice = await _ensure_user("ind_alice")
        bob = await _ensure_user("ind_bob")
        monkeypatch.setattr(get_settings(), "analytics_admins", [boss.username])

        # Clean up any previous clone/trigger test users.
        async with async_session() as s:
            await s.execute(delete(User).where(User.username.in_(["ind_clone", "ind_trig_u", "ind_null_u"])))
            await s.execute(delete(Group).where(Group.name.in_(["reuse-a", "reuse-b"])))
            await s.commit()

        # Create read & write PATs for boss and alice.
        async with async_session() as s:
            _p1, boss_read_pat = await create_pat(s, boss.id, "boss-ro", scope="read")
            _p2, boss_write_pat = await create_pat(s, boss.id, "boss-rw", scope="write")
            _p3, alice_write_pat = await create_pat(s, alice.id, "alice-rw", scope="write")

        # 1) Group ID reuse: User A (alice) creates group -> delete -> User B (bob) reuses SAME id!
        async with async_session() as s:
            g_a = Group(user_id=alice.id, type=InstrumentType.CN_STOCK.value, name="reuse-a")
            s.add(g_a)
            await s.commit()
            await s.refresh(g_a)
            reused_gid = g_a.id
            uuid_a = g_a.uuid
            assert uuid_a is not None
            await s.execute(delete(Group).where(Group.id == reused_gid))
            await s.commit()

            g_b = Group(id=reused_gid, user_id=bob.id, type=InstrumentType.CN_STOCK.value, name="reuse-b")
            s.add(g_b)
            await s.commit()
            await s.refresh(g_b)
            uuid_b = g_b.uuid
            assert g_b.id == reused_gid and uuid_b is not None and uuid_b != uuid_a

        # 2) Same-second username recreation reusing users.id:
        async with async_session() as s:
            clone_orig = await create_user(s, "ind_clone", "clonepw123")
            clone_uid = clone_orig.id
            clone_created = clone_orig.created_at
            clone_sid1 = clone_orig.subject_id
            assert clone_sid1 is not None

        async with _client() as ac:
            old_clone_hdrs = await _login_headers(ac, "ind_clone", "clonepw123")

        # Delete ind_clone and re-insert with EXACT SAME id, username, and same-second created_at!
        async with async_session() as s:
            await s.execute(delete(User).where(User.id == clone_uid))
            await s.commit()
            clone_new = User(
                id=clone_uid,
                username="ind_clone",
                hashed_password=clone_orig.hashed_password,
                is_active=True,
                created_at=clone_created,
            )
            s.add(clone_new)
            await s.commit()
            await s.refresh(clone_new)
            clone_sid2 = clone_new.subject_id
            assert clone_new.id == clone_uid
            assert clone_new.created_at == clone_created
            assert clone_sid2 is not None and clone_sid2 != clone_sid1

        # 3) Rollback-writer raw SQL INSERT without subject_id -> DB AFTER INSERT trigger backfills UUID4!
        async with async_session() as s:
            await s.execute(
                text(
                    "INSERT INTO users (username, hashed_password, is_active, subject_id) "
                    "VALUES (:u, :p, 1, NULL)"
                ),
                {"u": "ind_trig_u", "p": alice.hashed_password},
            )
            await s.commit()
            trig_u = await get_user_by_username(s, "ind_trig_u")
            assert trig_u is not None and trig_u.subject_id is not None
            parsed_uuid = uuid.UUID(trig_u.subject_id)
            assert parsed_uuid.version == 4
            assert parsed_uuid.variant == uuid.RFC_4122
            assert str(parsed_uuid) == trig_u.subject_id

        # 4) Manual NULL subject_id user (authenticating via PAT) -> fails closed!
        async with async_session() as s:
            null_u = await create_user(s, "ind_null_u", "nullpw123")
            _pn, null_u_pat = await create_pat(s, null_u.id, "null-sid-pat", scope="read")
            await s.execute(update(User).where(User.id == null_u.id).values(subject_id=None))
            await s.commit()

        # Seed run ledger rows for every visibility class.
        t0 = datetime(2026, 12, 15, 18, 5, tzinfo=CN_TZ)
        w0 = datetime(2026, 12, 15, 23, 59, tzinfo=CN_TZ)
        raw_err = sanitize_error("boom at /srv/secret/file.py?token=bmpat_secret123")

        async def _seed_run(scope_key: str, *, owner_sid: str | None = None, group_uuid: str | None = None, fail: bool = False):
            r = await acquire_run(TUE, scope_key, "cn", t0, w0, 3600, cutoff=CUTOFF_OK, db=adb)
            assert r.run_id and r.run_token
            await _publish_roster(
                adb, r.run_id, r.run_token, [RosterMember("cn_stock", "600000.SH", "SSE")],
                t0, owner_subject=owner_sid, group_uuid=group_uuid,
            )
            await finish_run(
                r.run_id, r.run_token, t0 + timedelta(seconds=5),
                hard_error_code="db_busy" if fail else None,
                error=raw_err if fail else None,
                cutoff=CUTOFF_OK, db=adb,
            )

        await _seed_run("scope:cn_stock:exchange", fail=True)
        await _seed_run(f"group:{uuid_a}", owner_sid=alice.subject_id, group_uuid=uuid_a, fail=True)
        await _seed_run(f"group:{uuid_b}", owner_sid=bob.subject_id, group_uuid=uuid_b)
        await _seed_run("group:old-clone-uuid", owner_sid=clone_sid1, group_uuid="old-clone-uuid")
        await _seed_run("group:null-owner-uuid", owner_sid=None, group_uuid="null-owner-uuid")
        await _seed_run("code:cn_stock:600000.SH", fail=True)
        await _seed_run("codes:abcdef012345")

        async with _client() as ac:
            boss_jwt = await _login_headers(ac, boss.username)
            alice_jwt = await _login_headers(ac, alice.username)
            bob_jwt = await _login_headers(ac, bob.username)
            new_clone_jwt = await _login_headers(ac, "ind_clone", "clonepw123")

            # Legacy JWT without sid -> 401!
            settings = get_settings()
            legacy_jwt = jwt.encode(
                {"sub": alice.username, "exp": datetime.now(UTC) + timedelta(hours=1)},
                settings.jwt_secret,
                algorithm=settings.jwt_algorithm,
            )
            assert (
                await ac.get(
                    "/api/v1/indicators/daily/latest?type=cn_stock",
                    headers={"Authorization": f"Bearer {legacy_jwt}"},
                )
            ).status_code == 401

            # Same-second recreated user: old JWT -> 401! New JWT cannot see old group ledger!
            assert (
                await ac.get("/api/v1/indicators/daily/runs", headers=old_clone_hdrs)
            ).status_code == 401
            r_clone = await ac.get(
                "/api/v1/indicators/daily/runs?scope_key=group:old-clone-uuid",
                headers=new_clone_jwt,
            )
            assert r_clone.status_code == 200 and r_clone.json() == []

            # Group ID reuse: bob sees group:<uuid_b>, NEVER alice's group:<uuid_a>!
            r_bob = await ac.get("/api/v1/indicators/daily/runs", headers=bob_jwt)
            assert r_bob.status_code == 200
            bob_scopes = {x["scope_key"] for x in r_bob.json()}
            assert f"group:{uuid_b}" in bob_scopes
            assert f"group:{uuid_a}" not in bob_scopes
            r_bob_probe = await ac.get(
                f"/api/v1/indicators/daily/runs?scope_key=group:{uuid_a}", headers=bob_jwt
            )
            assert r_bob_probe.status_code == 200 and r_bob_probe.json() == []

            # Non-admin write creds (alice JWT, alice write PAT) and admin's READ PAT -> include_error=true 403!
            for non_admin_hdrs in (
                alice_jwt,
                {"Authorization": f"Bearer {alice_write_pat}"},
                {"Authorization": f"Bearer {boss_read_pat}"},
            ):
                r_403 = await ac.get(
                    "/api/v1/indicators/daily/runs?include_error=true", headers=non_admin_hdrs
                )
                assert r_403.status_code == 403, r_403.text

            # Boss with READ PAT is NOT admin: cannot see code:* or alice's group!
            r_boss_ro = await ac.get(
                "/api/v1/indicators/daily/runs",
                headers={"Authorization": f"Bearer {boss_read_pat}"},
            )
            assert r_boss_ro.status_code == 200
            assert {x["scope_key"] for x in r_boss_ro.json()} == {"scope:cn_stock:exchange"}

            # Spec scenario: read PAT queries scoped full-market runs (non_session, partial,
            # unreconciled with provisional count, failed with error_code only and no error).
            await record_non_session(
                date(2026, 12, 13),
                "scope:cn_stock:exchange",
                "cn",
                datetime(2026, 12, 13, 15, 40, tzinfo=CN_TZ),
                cutoff=CUTOFF_OK,
                db=adb,
            )
            # Partial run on 2026-12-14 (1 fresh verified + 1 missing).
            d_part = date(2026, 12, 14)
            t_part = datetime(2026, 12, 14, 18, 5, tzinfo=CN_TZ)
            rp = await acquire_run(
                d_part, "scope:cn_stock:exchange", "cn", t_part,
                datetime(2026, 12, 14, 23, 59, tzinfo=CN_TZ), 3600, cutoff=CUTOFF_OK, db=adb,
            )
            assert rp.run_id and rp.run_token
            await _publish_roster(
                adb, rp.run_id, rp.run_token,
                [RosterMember("cn_stock", "600000.SH", "SSE"), RosterMember("cn_stock", "600001.SH", "SSE")],
                t_part,
            )
            await upsert_indicators(
                rp.run_id, rp.run_token,
                [_make_row("600000.SH", session_date=d_part, read_at=t_part)],
                t_part, cutoff=CUTOFF_OK, db=adb,
            )
            assert (await finish_run(rp.run_id, rp.run_token, t_part + timedelta(seconds=5), cutoff=CUTOFF_OK, db=adb)).status == "partial"

            # Unreconciled run on 2026-12-16 (provisional=1).
            t_unrec = datetime(2026, 12, 16, 15, 45, tzinfo=CN_TZ)
            ru = await acquire_run(
                WED, "scope:cn_stock:exchange", "cn", t_unrec,
                datetime(2026, 12, 16, 23, 59, tzinfo=CN_TZ), 3600, cutoff=CUTOFF_OK, db=adb,
            )
            assert ru.run_id and ru.run_token
            await _publish_roster(adb, ru.run_id, ru.run_token, [RosterMember("cn_stock", "600000.SH", "SSE")], t_unrec)
            await upsert_indicators(
                ru.run_id, ru.run_token,
                [_make_row("600000.SH", session_date=WED, read_at=t_unrec)],
                t_unrec, cutoff=CUTOFF_OK, db=adb,
            )
            assert (await finish_run(ru.run_id, ru.run_token, t_unrec + timedelta(seconds=5), cutoff=CUTOFF_OK, db=adb)).status == "unreconciled"

            r_scoped = await ac.get(
                "/api/v1/indicators/daily/runs?scope_key=scope:cn_stock:exchange&limit=5",
                headers={"Authorization": f"Bearer {boss_read_pat}"},
            )
            assert r_scoped.status_code == 200
            scoped_rows = r_scoped.json()
            assert [x["session_date"] for x in scoped_rows] == [
                WED.isoformat(),
                TUE.isoformat(),
                d_part.isoformat(),
                "2026-12-13",
            ]
            by_date = {x["session_date"]: x for x in scoped_rows}
            assert by_date[WED.isoformat()]["status"] == "unreconciled"
            assert by_date[WED.isoformat()]["provisional"] == 1
            assert by_date[d_part.isoformat()]["status"] == "partial"
            assert by_date["2026-12-13"]["status"] == "non_session"
            assert by_date[TUE.isoformat()]["status"] == "failed"
            assert by_date[TUE.isoformat()]["error_code"] == "db_busy"
            assert all("error" not in x for x in scoped_rows)

            # Alice sees scope:* and her own group:<uuid_a>; NO group:null-owner-uuid, NO code:*, NO error key!
            r_alice = await ac.get("/api/v1/indicators/daily/runs", headers=alice_jwt)
            assert r_alice.status_code == 200
            alice_rows = r_alice.json()
            assert {x["scope_key"] for x in alice_rows} == {
                "scope:cn_stock:exchange",
                f"group:{uuid_a}",
            }
            for row in alice_rows:
                assert "error" not in row
                if row["status"] == "failed":
                    assert row["error_code"] == "db_busy"

            # NULL caller subject_id fails closed: sees ONLY scope:*, NOT even group:null-owner-uuid!
            r_null = await ac.get(
                "/api/v1/indicators/daily/runs",
                headers={"Authorization": f"Bearer {null_u_pat}"},
            )
            assert r_null.status_code == 200
            assert {x["scope_key"] for x in r_null.json()} == {"scope:cn_stock:exchange"}

            # Admin (boss JWT and boss write PAT) with include_error=true -> 200, sees ALL scopes + sanitized error!
            for admin_hdrs in (boss_jwt, {"Authorization": f"Bearer {boss_write_pat}"}):
                r_adm = await ac.get(
                    "/api/v1/indicators/daily/runs?include_error=true", headers=admin_hdrs
                )
                assert r_adm.status_code == 200, r_adm.text
                adm_rows = r_adm.json()
                assert {x["scope_key"] for x in adm_rows} >= {
                    "scope:cn_stock:exchange",
                    f"group:{uuid_a}",
                    f"group:{uuid_b}",
                    "group:old-clone-uuid",
                    "group:null-owner-uuid",
                    "code:cn_stock:600000.SH",
                    "codes:abcdef012345",
                }
                failed_row = next(
                    x
                    for x in adm_rows
                    if x["scope_key"] == "scope:cn_stock:exchange"
                    and x["session_date"] == TUE.isoformat()
                )
                assert failed_row["error_code"] == "db_busy"
                assert failed_row["error"] == raw_err
                assert "bmpat_secret123" not in failed_row["error"]
    finally:
        await adb.dispose_analytics_engine()


# ---- 15. /api/v1/auth/refresh sid enforcement ------------------------------


async def test_auth_refresh_missing_sid_mismatched_sid_and_valid_refresh_issues_sid(
    tmp_path: Path, monkeypatch
):
    adb, _ = await _make_adb(tmp_path)
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        async with async_session() as s:
            await s.execute(delete(User).where(User.username == "ind_refresh_u"))
            await s.commit()
            u1 = await create_user(s, "ind_refresh_u", "refreshpw123")
            sid1 = u1.subject_id
            assert sid1 is not None

        settings = get_settings()
        async with _client() as ac:
            # 1) Valid login & valid refresh -> newly minted access token carries matching sid and works on /indicators!
            login_r = await ac.post(
                "/api/v1/auth/login",
                data={"username": "ind_refresh_u", "password": "refreshpw123"},
            )
            assert login_r.status_code == 200
            old_refresh = login_r.json()["refresh_token"]
            assert decode_token(old_refresh, settings)["sid"] == sid1

            ok_ref = await ac.post("/api/v1/auth/refresh", json={"refresh_token": old_refresh})
            assert ok_ref.status_code == 200
            new_access = ok_ref.json()["access_token"]
            assert decode_token(new_access, settings)["sid"] == sid1
            assert (
                await ac.get(
                    "/api/v1/indicators/daily/latest?type=cn_stock",
                    headers={"Authorization": f"Bearer {new_access}"},
                )
            ).status_code == 200

            # Spy on create_access_token to prove invalid refreshes NEVER mint tokens!
            mint_calls = [0]
            real_mint = auth_api.create_access_token

            def _spy_mint(*args, **kwargs):
                mint_calls[0] += 1
                return real_mint(*args, **kwargs)

            monkeypatch.setattr(auth_api, "create_access_token", _spy_mint)

            # 2) Refresh token missing sid -> 401 and zero mint calls.
            legacy_refresh = jwt.encode(
                {"sub": "ind_refresh_u", "exp": datetime.now(UTC) + timedelta(days=1)},
                settings.jwt_secret,
                algorithm=settings.jwt_algorithm,
            )
            r_no_sid = await ac.post("/api/v1/auth/refresh", json={"refresh_token": legacy_refresh})
            assert r_no_sid.status_code == 401
            assert mint_calls[0] == 0

            # 3) Recreate same username -> new subject_id -> old refresh token rejected (401) & zero mint calls!
            async with async_session() as s:
                await s.execute(delete(User).where(User.username == "ind_refresh_u"))
                await s.commit()
                u2 = await create_user(s, "ind_refresh_u", "refreshpw123")
                assert u2.subject_id != sid1

            r_mismatch = await ac.post("/api/v1/auth/refresh", json={"refresh_token": old_refresh})
            assert r_mismatch.status_code == 401
            assert mint_calls[0] == 0
    finally:
        await adb.dispose_analytics_engine()


# ---- 16. T-185 / T-184 Regressions: WAL preflight, primary cleanup, pool, AnyIO ----


async def test_cold_wal_preflight_respects_budget_without_blocking_event_loop(
    tmp_path: Path, monkeypatch
):
    """T-185 HIGH & T-188 H1: cold-checkout WAL preflight runs off-loop with
    GIL-releasing batched NumPy checksums + single-flight coalescing so
    concurrent cold checkouts do not stall the event loop, and slow/huge WALs
    strictly honor the request budget."""
    import app.core.analytics_db as adb_mod

    adb, db_path = await _make_adb(tmp_path, name="cold_wal.db", pool_size=6, max_overflow=0)
    try:
        await _ensure_user("ind_wal_user")
        assert adb.engine is not None
        await adb.engine.dispose()  # cold pool: next checkout runs do_connect WAL preflight!

        c_read = sqlite3.connect(str(db_path))
        c_write = sqlite3.connect(str(db_path))
        try:
            c_read.execute("BEGIN")
            c_read.execute("SELECT key FROM analytics_meta LIMIT 1").fetchall()
            c_write.execute("PRAGMA wal_autocheckpoint = 0")
            c_write.execute("BEGIN")
            blob = "x" * 3500
            c_write.execute("CREATE TABLE IF NOT EXISTS _wal_pad (id INTEGER PRIMARY KEY, pad TEXT)")
            c_write.executemany(
                "INSERT INTO _wal_pad (pad) VALUES (?)",
                [(blob,) for _ in range(6000)],
            )
            c_write.commit()
            c_write.close()

            wal_path = Path(f"{db_path}-wal")
            assert wal_path.exists() and wal_path.stat().st_size > 15 * 1024 * 1024

            app.dependency_overrides[get_analytics_db] = lambda: adb

            async def _run_with_heartbeat(coro):
                stop_hb = asyncio.Event()
                max_gap = [0.0]

                async def _heartbeat() -> None:
                    last = time.monotonic()
                    while not stop_hb.is_set():
                        await asyncio.sleep(0.01)
                        now = time.monotonic()
                        max_gap[0] = max(max_gap[0], now - last)
                        last = now

                hb_task = asyncio.create_task(_heartbeat())
                try:
                    res = await coro
                finally:
                    stop_hb.set()
                    await hb_task
                return res, max_gap[0]

            async with _client() as ac:
                hdrs = await _login_headers(ac, "ind_wal_user")

                # 1) 6 concurrent cold HTTP requests over a real >15 MiB WAL:
                #    all return 200 with zero GIL-starvation event-loop stall!
                resps, gap_fast = await _run_with_heartbeat(
                    asyncio.gather(
                        *[
                            ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
                            for _ in range(6)
                        ]
                    )
                )
                assert all(r.status_code == 200 for r in resps), [r.text for r in resps]
                assert gap_fast < 0.08, f"event loop stalled on 6 concurrent cold WAL checkouts: {gap_fast:.3f}s"

                # 2) Slow/huge WAL preflight exceeding request budget -> 503 query_budget_exceeded
                #    strictly within budget, no event-loop stall, zero pool slot leak!
                await adb.engine.dispose()
                orig_read_batch = adb_mod._read_wal_batch

                def _slow_read_batch(wf, max_bytes: int) -> bytes:
                    time.sleep(0.03)
                    return orig_read_batch(wf, max_bytes)

                monkeypatch.setattr(adb_mod, "_read_wal_batch", _slow_read_batch)
                monkeypatch.setattr(indicators_api, "REQUEST_BUDGET_S", 0.15)

                t0 = time.monotonic()
                r_slow, gap_slow = await _run_with_heartbeat(
                    ac.get("/api/v1/indicators/daily/latest?type=cn_stock", headers=hdrs)
                )
                elapsed = time.monotonic() - t0
                assert r_slow.status_code == 503, r_slow.text
                assert r_slow.json()["detail"]["code"] == "query_budget_exceeded"
                assert elapsed < 0.30, f"slow cold WAL preflight overran 0.15s budget: {elapsed:.3f}s"
                assert gap_slow < 0.06, f"event loop stalled during slow WAL preflight: {gap_slow:.3f}s"
                assert adb.engine.sync_engine.pool.checkedout() == 0
        finally:
            c_write.close()
            c_read.close()
    finally:
        await adb.dispose_analytics_engine()


async def test_delayed_primary_cleanup_bounded_by_budget_and_strictly_before_analytics(
    tmp_path: Path, monkeypatch
):
    """T-185 HIGH: primary DB close/rollback runs strictly INSIDE the 3s request
    budget and strictly BEFORE any analytics DB session opens."""
    from contextlib import asynccontextmanager

    adb, _ = await _make_adb(tmp_path, name="primary_order.db")
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        user = await _ensure_user("ind_prim_clean_u")
        t_ver = datetime(2026, 12, 15, 18, 5, tzinfo=CN_TZ)
        await _seed_settled_day(adb, TUE, [_make_row("600000.SH", session_date=TUE, read_at=t_ver)])

        async with async_session() as s:
            pat_th, tok_th = await create_pat(s, user.id, "th-clean", scope="read")
            pat_un, tok_un = await create_pat(s, user.id, "un-clean", scope="read")
            now_naive = datetime.now(UTC).replace(tzinfo=None)
            await s.execute(
                update(PersonalAccessToken)
                .where(PersonalAccessToken.id == pat_th.id)
                .values(last_used_at=now_naive - timedelta(seconds=5))
            )
            await s.execute(
                update(PersonalAccessToken)
                .where(PersonalAccessToken.id == pat_un.id)
                .values(last_used_at=now_naive - timedelta(seconds=120))
            )
            await s.commit()

        events_log: list[tuple[str, float]] = []
        primary_held = [False]
        overlap_seen = [False]
        analytics_opens = [0]
        orig_analytics_session = adb.analytics_session

        @asynccontextmanager
        async def _track_analytics(*args, **kwargs):
            analytics_opens[0] += 1
            if primary_held[0]:
                overlap_seen[0] = True
            events_log.append(("analytics_open", time.monotonic()))
            async with orig_analytics_session(*args, **kwargs) as sess:
                yield sess

        monkeypatch.setattr(adb, "analytics_session", _track_analytics)

        close_delay_s = [0.0]

        async def _delayed_get_db():
            async with async_session() as sess:
                primary_held[0] = True
                try:
                    yield sess
                finally:
                    if close_delay_s[0] > 0:
                        await asyncio.sleep(close_delay_s[0])
                    await sess.close()
                    primary_held[0] = False
                    events_log.append(("primary_closed", time.monotonic()))

        app.dependency_overrides[get_db] = _delayed_get_db

        async with _client() as ac:
            # Subtest A: Throttled PAT + 0.8s close delay (fits inside 3s budget) ->
            # returns 200, and primary DB is 100% closed BEFORE analytics DB opens!
            close_delay_s[0] = 0.8
            events_log.clear()
            overlap_seen[0] = False
            analytics_opens[0] = 0
            r_ok = await ac.get(
                "/api/v1/indicators/daily/latest?type=cn_stock",
                headers={"Authorization": f"Bearer {tok_th}"},
            )
            assert r_ok.status_code == 200, r_ok.text
            assert overlap_seen[0] is False
            assert [name for name, _ in events_log] == ["primary_closed", "analytics_open"]
            assert events_log[0][1] <= events_log[1][1]

            # Subtest B: Throttled PAT + close delay exceeding budget (0.8s > 0.35s) ->
            # returns 503 query_budget_exceeded within budget and opens ZERO analytics sessions!
            monkeypatch.setattr(indicators_api, "REQUEST_BUDGET_S", 0.35)
            close_delay_s[0] = 0.8
            analytics_opens[0] = 0
            t0 = time.monotonic()
            r_close_to = await ac.get(
                "/api/v1/indicators/daily/latest?type=cn_stock",
                headers={"Authorization": f"Bearer {tok_th}"},
            )
            el_b = time.monotonic() - t0
            assert r_close_to.status_code == 503, r_close_to.text
            assert r_close_to.json()["detail"]["code"] == "query_budget_exceeded"
            assert el_b <= 0.50, f"close timeout overran 0.35s budget: {el_b:.3f}s"
            assert analytics_opens[0] == 0

            # Subtest C: Native primary write lock + unthrottled PAT + 0.25s finalizer under
            # real 3.0s budget -> returns 503 strictly within <= 3.08s (never 3.25s+) and 0 analytics opens!
            monkeypatch.setattr(indicators_api, "REQUEST_BUDGET_S", 3.0)
            close_delay_s[0] = 0.25
            analytics_opens[0] = 0
            primary_path = sqlite_url_to_path(get_settings().database_url)
            assert primary_path is not None
            locker = sqlite3.connect(str(primary_path), isolation_level=None)
            try:
                locker.execute("BEGIN IMMEDIATE")
                t1 = time.monotonic()
                r_lock_to = await ac.get(
                    "/api/v1/indicators/daily/latest?type=cn_stock",
                    headers={"Authorization": f"Bearer {tok_un}"},
                )
                el_c = time.monotonic() - t1
            finally:
                locker.execute("ROLLBACK")
                locker.close()
            assert r_lock_to.status_code == 503, r_lock_to.text
            assert r_lock_to.json()["detail"]["code"] == "query_budget_exceeded"
            assert el_c <= 3.08, f"primary lock + 250ms finalizer overran 3s budget: {el_c:.3f}s"
            assert analytics_opens[0] == 0
    finally:
        # Allow any background primary cleanup task to settle before teardown.
        await asyncio.sleep(0.05)
        await adb.dispose_analytics_engine()


async def test_primary_queuepool_busy_timeout_restored_exclusively_at_checkin(tmp_path: Path):
    """T-185 MEDIUM: on a pooled primary DB engine, PRAGMA busy_timeout is
    restored to 30000 BEFORE pool check-in during PAT commit (never mutating a
    returned connection via a stale driver reference)."""
    adb, _ = await _make_adb(tmp_path, name="pool_bt.db")
    primary_url = get_settings().database_url
    pooled_engine = create_async_engine(primary_url, pool_size=1, max_overflow=0)
    pooled_sm = async_sessionmaker(pooled_engine, class_=AsyncSession, expire_on_commit=False)

    checkin_busy_timeouts: list[int] = []
    commit_busy_timeouts: list[int] = []

    @event.listens_for(pooled_engine.sync_engine, "connect")
    def _init_bt(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        try:
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.execute("PRAGMA foreign_keys=ON")
        finally:
            cur.close()

    @event.listens_for(pooled_engine.sync_engine, "commit")
    def _observe_commit_bt(sync_conn):
        val = sync_conn.exec_driver_sql("PRAGMA busy_timeout").scalar()
        commit_busy_timeouts.append(int(val))

    @event.listens_for(pooled_engine.sync_engine, "checkin")
    def _observe_checkin_bt(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        try:
            cur.execute("PRAGMA busy_timeout")
            checkin_busy_timeouts.append(int(cur.fetchone()[0]))
        finally:
            cur.close()

    async def _pooled_get_db():
        async with pooled_sm() as sess:
            yield sess

    app.dependency_overrides[get_analytics_db] = lambda: adb
    app.dependency_overrides[get_db] = _pooled_get_db
    try:
        user = await _ensure_user("ind_pool_bt_u")
        async with async_session() as s:
            pat, tok = await create_pat(s, user.id, "bt-commit", scope="read")
            await s.execute(
                update(PersonalAccessToken)
                .where(PersonalAccessToken.id == pat.id)
                .values(last_used_at=None)  # forces touch_last_used() commit!
            )
            await s.commit()

        async with _client() as ac:
            r = await ac.get(
                "/api/v1/indicators/daily/latest?type=cn_stock",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r.status_code == 200, r.text

        # Prove busy_timeout WAS actually tightened (< 30000) during PAT commit...
        assert commit_busy_timeouts and all(bt <= 3000 for bt in commit_busy_timeouts), commit_busy_timeouts
        # ...and restored to 30000 BEFORE pool check-in (exclusively while owned)!
        assert checkin_busy_timeouts
        assert all(bt == 30000 for bt in checkin_busy_timeouts), checkin_busy_timeouts

        # Next checkout on the reused pooled connection also has busy_timeout == 30000.
        async with pooled_sm() as verify_s:
            bt_next = (await verify_s.execute(text("PRAGMA busy_timeout"))).scalar_one()
            assert bt_next == 30000
    finally:
        await pooled_engine.dispose()
        await adb.dispose_analytics_engine()


async def test_anyio_threadpool_saturation_does_not_push_indicators_past_3s_budget(
    tmp_path: Path, monkeypatch
):
    """T-185 MEDIUM: all indicator route dependencies are async def so saturating
    AnyIO's default worker-thread limiter never delays requests or breaches 3s."""
    adb, _ = await _make_adb(tmp_path, name="anyio_sat.db")
    app.dependency_overrides[get_analytics_db] = lambda: adb
    try:
        user = await _ensure_user("ind_anyio_u")
        t_ver = datetime(2026, 12, 15, 18, 5, tzinfo=CN_TZ)
        await _seed_settled_day(adb, TUE, [_make_row("600000.SH", session_date=TUE, read_at=t_ver)])
        async with async_session() as s:
            _p, tok = await create_pat(s, user.id, "anyio-ro", scope="read")

        limiter = anyio.to_thread.current_default_thread_limiter()
        borrowers = [object() for _ in range(int(limiter.total_tokens - limiter.borrowed_tokens))]
        for b in borrowers:
            limiter.acquire_on_behalf_of_nowait(b)
        try:
            assert limiter.available_tokens == 0
            async with _client() as ac:
                # 1) Normal request succeeds fast despite 0 available AnyIO worker tokens!
                t0 = time.monotonic()
                r_ok = await ac.get(
                    "/api/v1/indicators/daily/latest?type=cn_stock",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                assert r_ok.status_code == 200, r_ok.text
                assert time.monotonic() - t0 < 1.0

                # 2) Budget-exceeded request (slow analytics query) stays strictly <= budget!
                monkeypatch.setattr(indicators_api, "REQUEST_BUDGET_S", 0.25)
                from contextlib import asynccontextmanager

                orig_sess = adb.analytics_session

                @asynccontextmanager
                async def _slow_sess(*args, **kwargs):
                    async with orig_sess(*args, **kwargs) as s:
                        await asyncio.sleep(1.0)
                        yield s

                monkeypatch.setattr(adb, "analytics_session", _slow_sess)
                t1 = time.monotonic()
                r_503 = await ac.get(
                    "/api/v1/indicators/daily/latest?type=cn_stock",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                el = time.monotonic() - t1
                assert r_503.status_code == 503
                assert r_503.json()["detail"]["code"] == "query_budget_exceeded"
                assert el <= 0.40, f"AnyIO saturation delayed 503 past budget: {el:.3f}s"
        finally:
            for b in borrowers:
                limiter.release_on_behalf_of(b)
    finally:
        await adb.dispose_analytics_engine()


async def test_real_sqlite_progress_handler_interrupts_slow_query_within_budget(tmp_path: Path):
    """T-184 L4: verify the native SQLite C progress_handler installed by
    ``_run_read_tx`` actively interrupts a CPU-bound SQLite statement at deadline."""
    from app.core.analytics_db import AnalyticsDbUnavailable
    from app.crud.daily_indicator_queries import _run_read_tx

    adb, _ = await _make_adb(tmp_path, name="prog_handler.db")
    try:
        t0 = time.monotonic()
        deadline = t0 + 0.12

        async def _cpu_bound_cte(sess: AsyncSession):
            # Recursive CTE burning millions of SQLite VM opcodes purely inside C SQLite.
            return (
                await sess.execute(
                    text(
                        "WITH RECURSIVE cnt(x) AS ("
                        "  SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 5000000"
                        ") SELECT SUM(x) FROM cnt"
                    )
                )
            ).scalar_one()

        with pytest.raises(AnalyticsDbUnavailable) as exc_info:
            await _run_read_tx(_cpu_bound_cte, db=adb, deadline=deadline)
        elapsed = time.monotonic() - t0
        assert exc_info.value.status_code == 503
        assert exc_info.value.code == "query_budget_exceeded"
        assert elapsed < 0.40, f"SQLite progress_handler failed to interrupt promptly: {elapsed:.3f}s"
    finally:
        await adb.dispose_analytics_engine()


async def test_primary_checkin_cancel_failed_restore_and_aborted_close_never_leak_1slot_pool(
    tmp_path: Path, monkeypatch
):
    """T-187 HIGH #1 & T-188 M2/L1/L2:
    1. Cancellation inside primary pool checkin PRAGMA restore during real PAT commit
       never leaks the 1-slot pool; next borrower succeeds immediately with 30000ms.
    2. A non-cancellation Exception in PRAGMA restore detaches/invalidates the dirty
       handle (never returning a short-timeout handle to the pool).
    3. Cancellation interrupting AsyncSession.close() after _close_impl detached
       _transaction still releases the underlying connection/fairy back to the 1-slot pool.
    """
    adb, _ = await _make_adb(tmp_path, name="primary_1slot.db")
    primary_url = get_settings().database_url
    pooled_engine = create_async_engine(primary_url, pool_size=1, max_overflow=0)
    pooled_sm = async_sessionmaker(pooled_engine, class_=AsyncSession, expire_on_commit=False)

    @event.listens_for(pooled_engine.sync_engine, "connect")
    def _init_bt(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        try:
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.execute("PRAGMA foreign_keys=ON")
        finally:
            cur.close()

    # Fault mode controller on AsyncAdapt_aiosqlite_cursor.execute for PRAGMA busy_timeout = 30000.
    from sqlalchemy.dialects.sqlite.aiosqlite import AsyncAdapt_aiosqlite_cursor

    fault_mode = ["none"]  # "cancel_delay" | "raise_error" | "none"
    target_dbapis: set[int] = set()

    @event.listens_for(pooled_engine.sync_engine, "checkout")
    def _track_pooled_dbapi(dbapi_conn, _rec, _proxy):
        target_dbapis.add(id(dbapi_conn))

    orig_adapt_exec = AsyncAdapt_aiosqlite_cursor.execute

    def _faulting_adapt_exec(self, operation, parameters=None):
        if (
            id(self._adapt_connection) in target_dbapis
            and isinstance(operation, str)
            and "busy_timeout = 30000" in operation
            and fault_mode[0] != "none"
        ):
            mode = fault_mode[0]
            fault_mode[0] = "none"
            if mode == "cancel_delay":
                from sqlalchemy.util import await_only

                await_only(asyncio.sleep(1.0))
            elif mode == "raise_error":
                raise sqlite3.OperationalError("injected restore failure")
        if parameters is None:
            return orig_adapt_exec(self, operation)
        return orig_adapt_exec(self, operation, parameters)

    monkeypatch.setattr(AsyncAdapt_aiosqlite_cursor, "execute", _faulting_adapt_exec)

    async def _pooled_get_db():
        async with pooled_sm() as sess:
            yield sess

    app.dependency_overrides[get_analytics_db] = lambda: adb
    app.dependency_overrides[get_db] = _pooled_get_db
    try:
        user = await _ensure_user("ind_1slot_u")
        async with async_session() as s:
            pat, tok = await create_pat(s, user.id, "one-slot", scope="read")

        async def _force_pat_write() -> None:
            async with async_session() as s:
                await s.execute(
                    update(PersonalAccessToken)
                    .where(PersonalAccessToken.id == pat.id)
                    .values(last_used_at=None)
                )
                await s.commit()

        async with _client() as ac:
            # --- Case 1 (T-187 HIGH #1 & T-188 M2): CancelledError inside checkin PRAGMA restore ---
            await _force_pat_write()
            fault_mode[0] = "cancel_delay"
            monkeypatch.setattr(indicators_api, "REQUEST_BUDGET_S", 0.25)
            r1 = await ac.get(
                "/api/v1/indicators/daily/latest?type=cn_stock",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r1.status_code == 503, r1.text
            assert r1.json()["detail"]["code"] == "query_budget_exceeded"
            # Wait briefly for any background close task, then prove 1-slot pool did NOT leak!
            await asyncio.sleep(0.05)
            assert pooled_engine.sync_engine.pool.checkedout() == 0

            # Next borrower on the 1-slot pool succeeds immediately with clean 30000ms handle!
            monkeypatch.setattr(indicators_api, "REQUEST_BUDGET_S", 3.0)
            r1_next = await ac.get(
                "/api/v1/indicators/daily/latest?type=cn_stock",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r1_next.status_code == 200, r1_next.text
            async with pooled_sm() as check_s:
                assert (await check_s.execute(text("PRAGMA busy_timeout"))).scalar_one() == 30000

            # --- Case 2 (T-188 L2): Exception in checkin PRAGMA restore invalidates dirty handle ---
            await _force_pat_write()
            fault_mode[0] = "raise_error"
            r2 = await ac.get(
                "/api/v1/indicators/daily/latest?type=cn_stock",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r2.status_code == 200, r2.text
            await asyncio.sleep(0.05)
            assert pooled_engine.sync_engine.pool.checkedout() == 0
            # Next checkout MUST have busy_timeout == 30000 (fresh connection, NOT dirty ~2900ms)!
            async with pooled_sm() as check_s:
                assert (await check_s.execute(text("PRAGMA busy_timeout"))).scalar_one() == 30000

            # --- Case 3 (T-188 L1): Cancel interrupting AsyncSession.close() after detach ---
            # Simulate _transaction detached before close stalls so a bare db.close() retry
            # would be a no-op; aborted cleanup MUST still release the 1-slot pool connection!
            orig_close = AsyncSession.close
            stall_once = [True]

            async def _stalling_close_after_detach(self: AsyncSession) -> None:
                if stall_once[0]:
                    stall_once[0] = False
                    # Detach SQLAlchemy's _transaction while keeping underlying sync_conn checked out.
                    sync_tx = self.sync_session.get_transaction()
                    if sync_tx is not None:
                        self.sync_session._transaction = None
                    await asyncio.sleep(1.0)
                    return
                await orig_close(self)

            monkeypatch.setattr(AsyncSession, "close", _stalling_close_after_detach)
            monkeypatch.setattr(indicators_api, "REQUEST_BUDGET_S", 0.20)
            r3 = await ac.get(
                "/api/v1/indicators/daily/latest?type=cn_stock",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r3.status_code == 503, r3.text
            assert r3.json()["detail"]["code"] == "query_budget_exceeded"
            for _ in range(100):
                if pooled_engine.sync_engine.pool.checkedout() == 0:
                    break
                await asyncio.sleep(0.01)
            assert pooled_engine.sync_engine.pool.checkedout() == 0

            # Next borrower on the 1-slot pool succeeds immediately!
            monkeypatch.setattr(indicators_api, "REQUEST_BUDGET_S", 3.0)
            r3_next = await ac.get(
                "/api/v1/indicators/daily/latest?type=cn_stock",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r3_next.status_code == 200, r3_next.text

            # --- Case 4 (T-190 HIGH): Already-closed primary aiosqlite driver during checkin restore ---
            # Closing the raw aiosqlite connection before restore faults makes raw_aio._conn raise
            # ValueError('no active connection'); checkin MUST NOT raise ValueError or leak the 1-slot pool!
            await _force_pat_write()
            close_before_restore = [True]
            orig_faulting_exec = AsyncAdapt_aiosqlite_cursor.execute

            def _closed_driver_restore_exec(self, operation, parameters=None):
                if (
                    close_before_restore[0]
                    and id(self._adapt_connection) in target_dbapis
                    and isinstance(operation, str)
                    and "busy_timeout = 30000" in operation
                ):
                    close_before_restore[0] = False
                    from sqlalchemy.util import await_only

                    raw_aio = self._adapt_connection._connection
                    await_only(raw_aio.close())
                    # Verify raw_aio._conn truly raises ValueError('no active connection') now!
                    with pytest.raises(ValueError, match="no active connection"):
                        _ = raw_aio._conn
                    raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
                if parameters is None:
                    return orig_faulting_exec(self, operation)
                return orig_faulting_exec(self, operation, parameters)

            monkeypatch.setattr(AsyncAdapt_aiosqlite_cursor, "execute", _closed_driver_restore_exec)
            r4 = await ac.get(
                "/api/v1/indicators/daily/latest?type=cn_stock",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r4.status_code == 200, r4.text
            await asyncio.sleep(0.05)
            assert pooled_engine.sync_engine.pool.checkedout() == 0
            # Next borrower on the 1-slot pool succeeds immediately with fresh 30000ms handle!
            async with pooled_sm() as check_s:
                assert (await check_s.execute(text("PRAGMA busy_timeout"))).scalar_one() == 30000

            # --- Case 5 (T-190 MEDIUM & T-193 MEDIUM): Direct cancellation of shielded child task inside aclose() ---
            # get_db() uses `async with pooled_sm() as sess:` whose __aexit__ runs
            # `await asyncio.shield(sess.close())` in a child Task. Directly cancelling that
            # shielded child during checkin restore MUST propagate CancelledError out of
            # _close_primary_resource / _authenticate_principal (never returning 200 or
            # opening analytics), release the 1-slot pool cleanly, AND leave zero retained
            # references in _DEFERRED_PRIMARY_CHECKIN_CANCELS so the child task is GC'd!
            import gc
            import weakref

            monkeypatch.setattr(AsyncAdapt_aiosqlite_cursor, "execute", orig_adapt_exec)
            cancel_shielded_child = [True]
            analytics_opens_c5 = [0]
            child_refs: list[weakref.ReferenceType[asyncio.Task[object]]] = []
            outer_task = asyncio.current_task()
            orig_adb_sess = adb.analytics_session

            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def _spy_adb_c5(*a, **kw):
                analytics_opens_c5[0] += 1
                async with orig_adb_sess(*a, **kw) as s:
                    yield s

            monkeypatch.setattr(adb, "analytics_session", _spy_adb_c5)

            def _cancel_child_restore_exec(self, operation, parameters=None):
                if (
                    cancel_shielded_child[0]
                    and id(self._adapt_connection) in target_dbapis
                    and isinstance(operation, str)
                    and "busy_timeout = 30000" in operation
                ):
                    cancel_shielded_child[0] = False
                    from sqlalchemy.util import await_only

                    child_task = asyncio.current_task()
                    assert child_task is not None and child_task is not outer_task
                    child_refs.append(weakref.ref(child_task))
                    child_task.cancel()
                    await_only(asyncio.sleep(0))
                if parameters is None:
                    return orig_adapt_exec(self, operation)
                return orig_adapt_exec(self, operation, parameters)

            monkeypatch.setattr(AsyncAdapt_aiosqlite_cursor, "execute", _cancel_child_restore_exec)
            # Throttled PAT -> checkin happens inside db_resource.aclose()'s shielded child task!
            with pytest.raises(asyncio.CancelledError):
                await ac.get(
                    "/api/v1/indicators/daily/latest?type=cn_stock",
                    headers={"Authorization": f"Bearer {tok}"},
                )
            assert analytics_opens_c5[0] == 0
            await asyncio.sleep(0.05)
            assert pooled_engine.sync_engine.pool.checkedout() == 0

            # Standalone _close_primary_resource also propagates shielded-child cancellation!
            cancel_shielded_child[0] = True
            gen = _pooled_get_db()
            sess_c5 = await anext(gen)
            await indicators_api._set_bounded_primary_busy_timeout(
                sess_c5, time.monotonic() + 3.0, []
            )
            with pytest.raises(asyncio.CancelledError):
                await indicators_api._close_primary_resource(
                    sess_c5, gen, is_async_gen=True
                )
            del sess_c5, gen
            await asyncio.sleep(0.05)
            assert pooled_engine.sync_engine.pool.checkedout() == 0

            # T-193 MEDIUM: _DEFERRED_PRIMARY_CHECKIN_CANCELS stayed empty and every cancelled
            # shielded child task is cleanly garbage-collected (no traceback reference cycle)!
            assert len(indicators_api._DEFERRED_PRIMARY_CHECKIN_CANCELS) == 0
            assert len(child_refs) == 2
            gc.collect()
            assert all(ref() is None for ref in child_refs), "cancelled shielded child task leaked past GC"

            # Next borrower on the 1-slot pool still succeeds with 200!
            r5_next = await ac.get(
                "/api/v1/indicators/daily/latest?type=cn_stock",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r5_next.status_code == 200, r5_next.text
    finally:
        await asyncio.sleep(0.05)
        await pooled_engine.dispose()
        await adb.dispose_analytics_engine()
