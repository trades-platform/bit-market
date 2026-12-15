"""End-to-end & adversarial tests for Task 5.6 (``daily_indicators_scan`` + ``analytics_maintenance``).

Uses per-test disposable ``tmp_path`` primary and analytics SQLite DBs, fake
providers backed by real ``SharedSlidingWindowRateLimiter`` stores, and an
injectable virtual clock. Covers every scenario in ``tasks.md`` section 5.6.
"""

from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.analytics_db import AnalyticsDatabase
from app.core.config import Settings
from app.core.database import Base, _add_missing_columns
from app.core.rate_limit import SharedSlidingWindowRateLimiter
from app.crud.daily_indicator import (
    SCAN_LOCK_NAME,
    LostLeaseError,
    RosterMember,
    acquire_lock,
    acquire_run,
    append_roster_batch,
    begin_roster,
    compute_roster_hash,
    create_intent,
    expire_stale_runs,
    finish_run,
    heartbeat,
    mark_dispatching,
    publish_roster,
    refresh_settled_covered,
    release_lock,
    renew_lock,
    retention_cutoff,
    upsert_indicators,
)
from app.crud.daily_indicator_maintenance import prune_expired
from app.crud.daily_indicator_queries import (
    latest_covered_date,
    skip_set,
    snapshot_page,
)
from app.models.analytics import (
    AnalyticsLock,
    AnalyticsMeta,
    DailyIndicator,
    DailyIndicatorDayStats,
    DailyIndicatorRetryIntent,
    DailyIndicatorRosterOverride,
    DailyIndicatorRun,
    DailyIndicatorSettledCovered,
)
from app.models.instrument import Group, Instrument
from app.models.scheduled_job import JobRun, ScheduledJob
from app.models.user import User
from app.scheduler.analytics_maintenance import RetrySweeper
from app.scheduler.manager import SchedulerManager
from app.scheduler.prewarm import _UNWARMED_JOBS
from app.services.indicators_run_guard import RunGuard
from app.services.indicators_snapshot import (
    CALC_VERSION,
    FINALITY_PROVISIONAL,
    FINALITY_VERIFIED,
    ComputedIndicatorRow,
    bar_fingerprint,
)
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs.daily_indicators_scan import (
    JOB_NAME,
    IndicatorScanFailed,
    run_daily_indicators_scan,
    validate,
)
from app.services.scheduler.runner import (
    IntentOrigin,
    JobRuntime,
    ManualOrigin,
    job_fingerprint,
    run_job,
)
from scripts.indicator_roster_override import create_roster_override

CN_TZ = ZoneInfo("Asia/Shanghai")
SESSION_T = date(2026, 4, 20)  # Monday trading day in xshg_xshe.json


def _cn_utc(day: date, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=CN_TZ).astimezone(UTC).replace(
        tzinfo=None
    )


def _make_bars(
    end_date: date,
    *,
    n: int = 160,
    base_close: float = 10.0,
    last_close: float | None = None,
    last_volume: float = 1_000_000.0,
    base_volume: float = 1_000_000.0,
    last_amount: float = 10_000_000.0,
) -> pd.DataFrame:
    dates = pd.bdate_range(end=pd.Timestamp(end_date), periods=n)
    idx = np.arange(n, dtype=float)
    closes = base_close * (1.0 + 0.002 * idx + 0.01 * np.sin(idx * 0.3))
    highs = closes * 1.015
    lows = closes * 0.985
    opens = closes * 0.998
    vols = np.full(n, base_volume, dtype=float)
    amts = closes * vols
    if last_close is not None:
        closes[-1] = last_close
        highs[-1] = last_close * 1.015
        lows[-1] = last_close * 0.985
        opens[-1] = last_close * 0.998
    vols[-1] = last_volume
    amts[-1] = last_amount
    return pd.DataFrame(
        {
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": vols,
            "amount": amts,
        },
        index=dates,
    )


class VirtualClock:
    """Injectable UTC naive clock + async sleep advancing virtual time instantly."""

    def __init__(self, start_utc: datetime) -> None:
        self.now_utc = start_utc
        self.slept: list[float] = []

    def now(self) -> datetime:
        return self.now_utc

    def advance(self, seconds: float) -> None:
        self.now_utc += timedelta(seconds=seconds)

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now_utc += timedelta(seconds=seconds)
        await asyncio.sleep(0)


class FakeScanProvider:
    """Fake ``MarketDataProvider`` that charges ``rate_limiters`` on every fetch call."""

    def __init__(
        self,
        frames_fn: Callable[[list[str]], dict[str, pd.DataFrame]],
        *,
        rate_limiters: Any = None,
        **_: Any,
    ) -> None:
        self._frames_fn = frames_fn
        self._rate_limiters = rate_limiters
        self.calls: list[list[str]] = []

    def fetch(
        self,
        codes: list[str],
        min_bars: int = 160,
        freq: str | None = None,
        *,
        markets: Mapping[str, str] | None = None,
    ) -> tuple[dict[str, pd.DataFrame], list[str]]:
        limiter = self._rate_limiters.get("tickflow") if self._rate_limiters is not None else None
        if limiter is not None:
            limiter.acquire()
        self.calls.append(list(codes))
        data = self._frames_fn(list(codes))
        skipped = [c for c in codes if c not in data or data[c] is None or data[c].empty]
        return data, skipped


class _UnusedKline:
    def __init__(self) -> None:
        self.calls = 0

    async def fetch(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        raise AssertionError("daily_indicators_scan must NEVER call ctx.kline.fetch")

    async def fetch_many(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        raise AssertionError("daily_indicators_scan must NEVER call ctx.kline.fetch_many")


class JobTestEnv:
    """Self-contained primary DB + analytics DB + rate-limit DB in ``tmp_path``."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.primary_path = tmp_path / "primary.db"
        self.analytics_path = tmp_path / "analytics.db"
        self.rl_path = tmp_path / "rate_limit.db"
        self.primary_engine = create_async_engine(
            f"sqlite+aiosqlite:///{self.primary_path}", echo=False
        )
        self.primary_sm = async_sessionmaker(
            self.primary_engine, class_=AsyncSession, expire_on_commit=False
        )
        self.analytics_db = AnalyticsDatabase(
            analytics_url=f"sqlite+aiosqlite:///{self.analytics_path}",
            primary_url=f"sqlite+aiosqlite:///{self.primary_path}",
            rate_limit_db_path=str(self.rl_path),
        )
        self.limiter = SharedSlidingWindowRateLimiter(
            self.rl_path, max_calls=120, window=60.0
        )
        self.settings = Settings(
            database_url=f"sqlite+aiosqlite:///{self.primary_path}",
            analytics_database_url=f"sqlite+aiosqlite:///{self.analytics_path}",
            rate_limit_db_path=str(self.rl_path),
            daily_indicator_exchange_domains=["cn_stock"],
            daily_indicator_roster_baseline={},
        )
        self.kline = _UnusedKline()

    async def setup(self) -> None:
        import app.models  # noqa: F401

        async with self.primary_engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(_add_missing_columns)
        assert await self.analytics_db.init_analytics_db() is True

    async def teardown(self) -> None:
        await self.analytics_db.dispose_analytics_engine()
        await self.primary_engine.dispose()

    def make_ctx(
        self,
        db: AsyncSession,
        *,
        origin: Any = None,
        job_id: int | None = None,
    ) -> JobContext:
        return JobContext(
            db=db,
            kline=self.kline,
            settings=self.settings,
            origin=origin,
            job_id=job_id,
        )

    async def seed_user_and_instruments(
        self,
        items: Sequence[tuple[str, str, str]],
        *,
        username: str = "alice",
    ) -> User:
        async with self.primary_sm() as db:
            user = User(
                username=username,
                hashed_password="x",
                subject_id=str(uuid4()),
            )
            db.add(user)
            await db.flush()
            for inst_type, code, name in items:
                db.add(Instrument(user_id=user.id, type=inst_type, code=code, name=name))
            await db.commit()
            return user


@pytest.fixture
async def env(tmp_path: Path):
    e = JobTestEnv(tmp_path)
    await e.setup()
    try:
        yield e
    finally:
        await e.teardown()


def _bench_frames(session_date: date) -> dict[str, pd.DataFrame]:
    return {
        "510300.SH": _make_bars(session_date, n=40, base_close=4.0),
        "159919.SZ": _make_bars(session_date, n=40, base_close=4.2),
    }


# =============================================== 1. Finality & reread proof


async def test_finality_persisted_reread_proof_takeover_12m_vs_5m(env: JobTestEnv) -> None:
    """Run A writes provisional at 15:43 & crashes; B at +5m stays provisional; C at +12m reconciles."""
    await env.seed_user_and_instruments([("cn_stock", "600519.SH", "茅台")])
    stock_df = _make_bars(SESSION_T, base_close=100.0, last_close=150.0)
    fp_a = bar_fingerprint(stock_df.iloc[-1])

    # Run A writes provisional row at 15:43 and crashes (leaving expired running lease).
    t_a = _cn_utc(SESSION_T, 15, 43)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    acq_a = await acquire_run(
        SESSION_T, "code:cn_stock:600519.SH", "cn", t_a, win_end, 3600, db=env.analytics_db
    )
    assert acq_a.outcome == "acquired" and acq_a.run_id and acq_a.run_token
    member = RosterMember(type="cn_stock", code="600519.SH", exchange="SSE")
    await begin_roster(
        acq_a.run_id, acq_a.run_token, 1, compute_roster_hash([member]), t_a, db=env.analytics_db
    )
    await append_roster_batch(acq_a.run_id, acq_a.run_token, [member], t_a, db=env.analytics_db)
    await publish_roster(acq_a.run_id, acq_a.run_token, t_a, db=env.analytics_db)
    row_a = ComputedIndicatorRow(
        session_date=SESSION_T,
        type="cn_stock",
        code="600519.SH",
        last_bar_date=SESSION_T,
        is_fresh=True,
        bar_fp=fp_a,
        read_at=t_a.replace(tzinfo=UTC),
        bars_count=160,
        gapped=False,
        source="tickflow",
        calc_version=CALC_VERSION,
        close=150.0,
        amount_20d_med=1e7,
        slope20=0.1,
        slope26=0.1,
        eff25=0.5,
        rsrs_z40=1.0,
        rsrs_z120=1.0,
    )
    await upsert_indicators(
        acq_a.run_id, acq_a.run_token, [row_a], t_a, db=env.analytics_db
    )
    # Run A crashes: lease expires after 90s; expire_stale_runs marks it interrupted.
    await expire_stale_runs(t_a + timedelta(minutes=2), db=env.analytics_db)

    # Run B takes over 5 minutes later (15:48): single round (stops via budget/timeout before +10m)
    # -> gap is only 300s < 600s, so row stays provisional (finality=0)!
    t_b = _cn_utc(SESSION_T, 15, 48)
    acq_b = await acquire_run(
        SESSION_T, "code:cn_stock:600519.SH", "cn", t_b, win_end, 3600, db=env.analytics_db
    )
    assert acq_b.outcome == "acquired" and acq_b.run_id and acq_b.run_token
    row_b = ComputedIndicatorRow(**{**row_a.__dict__, "read_at": t_b.replace(tzinfo=UTC)})
    await upsert_indicators(
        acq_b.run_id, acq_b.run_token, [row_b], t_b, db=env.analytics_db
    )
    async with env.analytics_db.analytics_session() as adb:
        ind = (
            await adb.execute(
                select(DailyIndicator).where(
                    DailyIndicator.session_date == SESSION_T,
                    DailyIndicator.code == "600519.SH",
                )
            )
        ).scalar_one()
        assert ind.finality == FINALITY_PROVISIONAL
        assert ind.read_at == t_a  # Early same-fp reread must NOT reset the 600s clock!
    await finish_run(
        acq_b.run_id, acq_b.run_token, t_b, stop_reason="timeout", db=env.analytics_db
    )

    # Run C takes over at 15:55 (12 min after Run A's persisted read_at=15:43!):
    # Round 0 immediately reconciles 0 -> 1 from persisted bar_fp & read_at with ZERO extra round sleep!
    clock_c = VirtualClock(_cn_utc(SESSION_T, 15, 55))
    frames = {**_bench_frames(SESSION_T), "600519.SH": stock_df}
    prov_c_holder: list[FakeScanProvider] = []

    def _factory(**kwargs: Any) -> FakeScanProvider:
        p = FakeScanProvider(lambda codes: {c: frames[c] for c in codes if c in frames}, **kwargs)
        prov_c_holder.append(p)
        return p

    async with env.primary_sm() as db:
        res = await run_daily_indicators_scan(
            env.make_ctx(db),
            None,
            code="600519.SH",
            scope_type="cn_stock",
            now_fn=clock_c.now,
            sleep_fn=clock_c.sleep,
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
            provider_factory=_factory,
            benchmark_gap_s=60.0,
        )
    assert res["payload"] is None
    assert res["state"]["status"] == "complete"
    assert res["state"]["reconciled"] == 1
    assert res["state"]["provisional"] == 0
    # Only the 60s benchmark sleep occurred (stepped in 30s virtual heartbeat slices); NO 600s reconcile wait!
    assert sum(clock_c.slept) == pytest.approx(60.0)


async def test_finality_frozen_incomplete_bar_verify_correction_and_skip_rules(
    env: JobTestEnv,
) -> None:
    """Frozen incomplete bar reconciles at 15:53 (not skipped at 16:30), corrected to 2 at 18:05."""
    await env.seed_user_and_instruments(
        [
            ("cn_stock", "600519.SH", "茅台"),
            ("cn_stock", "000001.SZ", "平安"),
            ("cn_stock", "600036.SH", "招行"),
        ]
    )
    # 600519.SH: frozen incomplete bar (close=140) at 15:43 & 15:53 -> final EOD (close=155) at 18:05.
    # 000001.SZ: stable bar (close=12) across 15:43, 15:53, 18:05 -> verified unchanged at 18:05.
    # 600036.SH: missing on round 0, arrives late on round 1 -> stays provisional after round 1!
    phase = ["r0"]
    df_600519_inc = _make_bars(SESSION_T, base_close=100.0, last_close=140.0, last_volume=800_000.0)
    df_600519_eod = _make_bars(SESSION_T, base_close=100.0, last_close=155.0, last_volume=1_200_000.0)
    df_000001 = _make_bars(SESSION_T, base_close=10.0, last_close=12.0)
    df_600036_late = _make_bars(SESSION_T, base_close=30.0, last_close=35.0)
    bench = _bench_frames(SESSION_T)

    def _frames_for(codes: list[str]) -> dict[str, pd.DataFrame]:
        out: dict[str, pd.DataFrame] = {}
        for c in codes:
            if c in bench:
                out[c] = bench[c]
            elif c == "600519.SH":
                out[c] = df_600519_eod if phase[0] == "verify" else df_600519_inc
            elif c == "000001.SZ":
                out[c] = df_000001
            elif c == "600036.SH" and phase[0] != "r0":
                out[c] = df_600036_late
        return out

    # Run 1 at 15:43 with retry_rounds=1: 600519 & 000001 reconcile at 15:53; 600036 arrives late -> provisional!
    clock = VirtualClock(_cn_utc(SESSION_T, 15, 43))
    call_idx = [0]

    def _factory_r1(**kwargs: Any) -> FakeScanProvider:
        def _fn(codes: list[str]) -> dict[str, pd.DataFrame]:
            if any(c not in bench for c in codes):
                call_idx[0] += 1
                phase[0] = "r0" if call_idx[0] == 1 else "r1"
            return _frames_for(codes)

        return FakeScanProvider(_fn, **kwargs)

    async with env.primary_sm() as db:
        r1 = await run_daily_indicators_scan(
            env.make_ctx(db),
            None,
            scope_type="cn_stock",
            retry_rounds=1,
            retry_interval_s=600,
            run_timeout_s=1800,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
            provider_factory=_factory_r1,
        )
    # 600036 arrived only on Round 1 -> still provisional -> status == unreconciled!
    assert r1["state"]["status"] == "unreconciled"
    assert r1["state"]["reconciled"] == 2
    assert r1["state"]["provisional"] == 1

    # Reconciled rows (finality=1) MUST NOT be in skip_set!
    members = [
        RosterMember("cn_stock", "600519.SH", "SSE"),
        RosterMember("cn_stock", "000001.SZ", "SZSE"),
        RosterMember("cn_stock", "600036.SH", "SSE"),
    ]
    sk = await skip_set(SESSION_T, members, db=env.analytics_db)
    assert sk == set()

    # 16:30 rerun does NOT skip reconciled rows (all 3 fetched; 600036 now reconciles too!).
    clock_1630 = VirtualClock(_cn_utc(SESSION_T, 16, 30))
    phase[0] = "r1"
    fetched_1630: list[str] = []

    def _factory_1630(**kwargs: Any) -> FakeScanProvider:
        def _fn(codes: list[str]) -> dict[str, pd.DataFrame]:
            fetched_1630.extend(c for c in codes if c not in bench)
            return _frames_for(codes)

        return FakeScanProvider(_fn, **kwargs)

    async with env.primary_sm() as db:
        r2 = await run_daily_indicators_scan(
            env.make_ctx(db),
            None,
            scope_type="cn_stock",
            retry_rounds=1,
            now_fn=clock_1630.now,
            sleep_fn=clock_1630.sleep,
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
            provider_factory=_factory_1630,
        )
    assert set(fetched_1630) == {"600519.SH", "000001.SZ", "600036.SH"}
    assert r2["state"]["status"] == "complete"
    assert r2["state"]["reconciled"] == 3 and r2["state"]["verified"] == 0

    # Record 000001.SZ slope20 before verify so we prove matching verify leaves value unchanged.
    async with env.analytics_db.analytics_session() as adb:
        before_000001 = (
            await adb.execute(
                select(DailyIndicator).where(
                    DailyIndicator.session_date == SESSION_T, DailyIndicator.code == "000001.SZ"
                )
            )
        ).scalar_one()
        slope_000001_before = before_000001.slope20

    # 18:05 verify run: 600519.SH overwritten with final EOD close=155 & finality=2; 000001 -> 2 unchanged.
    clock_1805 = VirtualClock(_cn_utc(SESSION_T, 18, 5))
    phase[0] = "verify"
    async with env.primary_sm() as db:
        r3 = await run_daily_indicators_scan(
            env.make_ctx(db),
            None,
            scope_type="cn_stock",
            now_fn=clock_1805.now,
            sleep_fn=clock_1805.sleep,
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
            provider_factory=lambda **kw: FakeScanProvider(_frames_for, **kw),
        )
    assert r3["state"]["status"] == "complete"
    assert r3["state"]["verified"] == 3
    async with env.analytics_db.analytics_session() as adb:
        after_600519 = (
            await adb.execute(
                select(DailyIndicator).where(
                    DailyIndicator.session_date == SESSION_T, DailyIndicator.code == "600519.SH"
                )
            )
        ).scalar_one()
        after_000001 = (
            await adb.execute(
                select(DailyIndicator).where(
                    DailyIndicator.session_date == SESSION_T, DailyIndicator.code == "000001.SZ"
                )
            )
        ).scalar_one()
        assert after_600519.finality == FINALITY_VERIFIED
        assert after_600519.close == pytest.approx(155.0)
        assert after_000001.finality == FINALITY_VERIFIED
        assert after_000001.slope20 == pytest.approx(slope_000001_before)

    # All verified -> rerun at 18:20 issues ZERO kline requests for roster members!
    clock_1820 = VirtualClock(_cn_utc(SESSION_T, 18, 20))
    member_fetches_after_verify: list[str] = []

    def _factory_1820(**kwargs: Any) -> FakeScanProvider:
        def _fn(codes: list[str]) -> dict[str, pd.DataFrame]:
            member_fetches_after_verify.extend(c for c in codes if c not in bench)
            return _frames_for(codes)

        return FakeScanProvider(_fn, **kwargs)

    async with env.primary_sm() as db:
        r4 = await run_daily_indicators_scan(
            env.make_ctx(db),
            None,
            scope_type="cn_stock",
            now_fn=clock_1820.now,
            sleep_fn=clock_1820.sleep,
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
            provider_factory=_factory_1820,
        )
    assert r4["state"]["status"] == "complete"
    assert member_fetches_after_verify == []


async def test_suspended_stale_row_never_provisional_and_failed_run_verified_at_1800(
    env: JobTestEnv,
) -> None:
    """Suspended stale code -> partial/provisional=0; failed run w/ fresh rows gets verify intent >=18:00."""
    await env.seed_user_and_instruments([("cn_stock", "600519.SH", "茅台")])
    stale_df = _make_bars(date(2026, 4, 17), base_close=100.0)  # Friday before Monday SESSION_T
    bench = _bench_frames(SESSION_T)
    clock = VirtualClock(_cn_utc(SESSION_T, 15, 45))

    async with env.primary_sm() as db:
        res = await run_daily_indicators_scan(
            env.make_ctx(db),
            None,
            code="600519.SH",
            scope_type="cn_stock",
            retry_rounds=1,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
            provider_factory=lambda **kw: FakeScanProvider(
                lambda codes: {c: bench.get(c, stale_df) for c in codes},
                **kw,
            ),
        )
    assert res["state"]["status"] == "partial"
    assert res["state"]["stale"] == 1
    assert res["state"]["provisional"] == 0

    # Even with fresh_only=False, stale row MUST report provisional=False!
    page = await snapshot_page(
        "cn_stock", session_date=SESSION_T, fresh_only=False, db=env.analytics_db
    )
    assert len(page.items) == 1
    assert page.items[0].is_fresh is False
    assert page.items[0].provisional is False

    # Now test a failed run (db_busy at 15:43) that already persisted a fresh 0/1 row ->
    # at 18:00 sweeper emits a `verify` intent and verify run sets finality=2!
    async with env.primary_sm() as db:
        job = ScheduledJob(
            name="snap-fail-verify",
            job_name=JOB_NAME,
            code="000001.SZ",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"times": ["15:43"]},
            params={"scope_type": "cn_stock"},
            channels=[],
            enabled=True,
        )
        db.add(job)
        await db.commit()
        await db.refresh(job)
        job_id = job.id
        jfp = job_fingerprint(job)
        assert jfp is not None

    t_1543 = _cn_utc(SESSION_T, 15, 43)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    acq = await acquire_run(
        SESSION_T,
        "code:cn_stock:000001.SZ",
        "cn",
        t_1543,
        win_end,
        3600,
        job_id=job_id,
        job_fingerprint=jfp,
        db=env.analytics_db,
    )
    assert acq.run_id and acq.run_token
    m = RosterMember("cn_stock", "000001.SZ", "SZSE")
    await begin_roster(
        acq.run_id, acq.run_token, 1, compute_roster_hash([m]), t_1543, db=env.analytics_db
    )
    await append_roster_batch(acq.run_id, acq.run_token, [m], t_1543, db=env.analytics_db)
    await publish_roster(acq.run_id, acq.run_token, t_1543, db=env.analytics_db)
    fresh_df = _make_bars(SESSION_T, base_close=12.0)
    row0 = ComputedIndicatorRow(
        session_date=SESSION_T,
        type="cn_stock",
        code="000001.SZ",
        last_bar_date=SESSION_T,
        is_fresh=True,
        bar_fp=bar_fingerprint(fresh_df.iloc[-1]),
        read_at=t_1543.replace(tzinfo=UTC),
        bars_count=160,
        gapped=False,
        source="tickflow",
        calc_version=CALC_VERSION,
        close=12.0,
        amount_20d_med=1e7,
        slope20=0.1,
        slope26=0.1,
        eff25=0.5,
        rsrs_z40=1.0,
        rsrs_z120=1.0,
    )
    await upsert_indicators(acq.run_id, acq.run_token, [row0], t_1543, db=env.analytics_db)
    term_fail = await finish_run(
        acq.run_id,
        acq.run_token,
        t_1543,
        hard_error_code="db_busy",
        error="simulated db_busy",
        db=env.analytics_db,
    )
    assert term_fail.status == "failed" and term_fail.provisional == 1 and term_fail.verified_at is None

    dispatched: list[IntentOrigin] = []

    class _CaptureMgr:
        def run_now(self, j: ScheduledJob, origin: Any = None) -> bool:
            if isinstance(origin, IntentOrigin):
                dispatched.append(origin)
            return True

    sweeper = RetrySweeper(
        _CaptureMgr(),
        primary_session_factory=env.primary_sm,
        analytics_db=env.analytics_db,
    )
    # 17:59:59 -> NO verify intent yet!
    s_before = await sweeper.run_once(now=_cn_utc(SESSION_T, 17, 59, 59))
    assert s_before.created_intents == 0 and dispatched == []

    # 18:00:00 exact boundary -> emits & dispatches verify intent!
    s_at = await sweeper.run_once(now=_cn_utc(SESSION_T, 18, 0, 0))
    assert s_at.created_intents == 1 and len(dispatched) == 1
    assert dispatched[0].kind == "verify"

    # Execute the dispatched verify intent -> row becomes finality=2 & verified_at populated!
    clock_v = VirtualClock(_cn_utc(SESSION_T, 18, 0, 5))
    async with env.primary_sm() as db:
        v_res = await run_daily_indicators_scan(
            env.make_ctx(db, origin=dispatched[0], job_id=job_id),
            None,
            code="000001.SZ",
            scope_type="cn_stock",
            now_fn=clock_v.now,
            sleep_fn=clock_v.sleep,
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
            provider_factory=lambda **kw: FakeScanProvider(
                lambda codes: {c: bench.get(c, fresh_df) for c in codes},
                **kw,
            ),
        )
    assert v_res["state"]["status"] == "complete" and v_res["state"]["verified"] == 1
    async with env.analytics_db.analytics_session() as adb:
        run_row = await adb.get(DailyIndicatorRun, acq.run_id)
        assert run_row is not None and run_row.verified_at is not None and run_row.verify_runs == 1


# ================================ 2. Terminal priority, boundaries & lock wait


def _make_200_members() -> list[RosterMember]:
    return [RosterMember("cn_stock", f"60{i:04d}.SH", "SSE") for i in range(200)]


def _dummy_row(code: str, read_at: datetime, *, fresh: bool = True) -> ComputedIndicatorRow:
    return ComputedIndicatorRow(
        session_date=SESSION_T,
        type="cn_stock",
        code=code,
        last_bar_date=SESSION_T if fresh else date(2026, 4, 17),
        is_fresh=fresh,
        bar_fp=f"fp_{code}"[:16] if fresh else None,
        read_at=read_at.replace(tzinfo=UTC),
        bars_count=160,
        gapped=False,
        source="tickflow",
        calc_version=CALC_VERSION,
        close=10.0,
        amount_20d_med=1e7,
        slope20=0.1,
        slope26=0.1,
        eff25=0.5,
        rsrs_z40=1.0,
        rsrs_z120=1.0,
    )


async def test_terminal_priority_timeout_lost_lease_hard_fail_source_incomplete_and_budget(
    env: JobTestEnv,
) -> None:
    """Verify D9 priority ①->④: hard fail > source_incomplete > unreconciled > complete/partial."""
    t0 = _cn_utc(SESSION_T, 15, 43)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    members_200 = _make_200_members()

    # (a) Timeout after Round 0 with >=50% fresh + provisional -> unreconciled / timeout (NEVER failed/timeout).
    acq_a = await acquire_run(
        SESSION_T, "codes:timeout_unrec", "cn", t0, win_end, 1800, db=env.analytics_db
    )
    assert acq_a.run_id and acq_a.run_token
    await begin_roster(
        acq_a.run_id, acq_a.run_token, 2, compute_roster_hash(members_200[:2]), t0, db=env.analytics_db
    )
    await append_roster_batch(acq_a.run_id, acq_a.run_token, members_200[:2], t0, db=env.analytics_db)
    await publish_roster(acq_a.run_id, acq_a.run_token, t0, db=env.analytics_db)
    await upsert_indicators(
        acq_a.run_id,
        acq_a.run_token,
        [_dummy_row(m.code, t0) for m in members_200[:2]],
        t0,
        db=env.analytics_db,
    )
    term_a = await finish_run(
        acq_a.run_id, acq_a.run_token, t0, stop_reason="timeout", db=env.analytics_db
    )
    assert term_a.status == "unreconciled" and term_a.error_code == "timeout"

    # (b) Budget exhausted with ready roster & >=50% fresh -> unreconciled / request_budget.
    acq_b = await acquire_run(
        SESSION_T, "codes:budget_unrec", "cn", t0, win_end, 1800, db=env.analytics_db
    )
    assert acq_b.run_id and acq_b.run_token
    await begin_roster(
        acq_b.run_id, acq_b.run_token, 2, compute_roster_hash(members_200[:2]), t0, db=env.analytics_db
    )
    await append_roster_batch(acq_b.run_id, acq_b.run_token, members_200[:2], t0, db=env.analytics_db)
    await publish_roster(acq_b.run_id, acq_b.run_token, t0, db=env.analytics_db)
    term_b = await finish_run(
        acq_b.run_id, acq_b.run_token, t0, stop_reason="request_budget", db=env.analytics_db
    )
    assert term_b.status == "unreconciled" and term_b.error_code == "request_budget"

    # (c) Hard failure overrides unreconciled even with provisional rows present.
    acq_c = await acquire_run(
        SESSION_T, "codes:hard_vs_unrec", "cn", t0, win_end, 1800, db=env.analytics_db
    )
    assert acq_c.run_id and acq_c.run_token
    await begin_roster(
        acq_c.run_id, acq_c.run_token, 2, compute_roster_hash(members_200[:2]), t0, db=env.analytics_db
    )
    await append_roster_batch(acq_c.run_id, acq_c.run_token, members_200[:2], t0, db=env.analytics_db)
    await publish_roster(acq_c.run_id, acq_c.run_token, t0, db=env.analytics_db)
    term_c = await finish_run(
        acq_c.run_id, acq_c.run_token, t0, hard_error_code="db_busy", db=env.analytics_db
    )
    assert term_c.status == "failed" and term_c.error_code == "db_busy" and term_c.provisional == 2

    # (d) source_incomplete overrides unreconciled for timeout, request_budget, AND cancelled (200 ready, 80 fresh).
    for reason in ("timeout", "request_budget", "cancelled"):
        acq_s = await acquire_run(
            SESSION_T, f"codes:src_inc_{reason}", "cn", t0, win_end, 1800, db=env.analytics_db
        )
        assert acq_s.run_id and acq_s.run_token
        await begin_roster(
            acq_s.run_id,
            acq_s.run_token,
            len(members_200),
            compute_roster_hash(members_200),
            t0,
            db=env.analytics_db,
        )
        await append_roster_batch(
            acq_s.run_id, acq_s.run_token, members_200, t0, db=env.analytics_db
        )
        await publish_roster(acq_s.run_id, acq_s.run_token, t0, db=env.analytics_db)
        if reason == "timeout":
            await upsert_indicators(
                acq_s.run_id,
                acq_s.run_token,
                [_dummy_row(m.code, t0) for m in members_200[:80]],
                t0,
                db=env.analytics_db,
            )
        term_s = await finish_run(
            acq_s.run_id,
            acq_s.run_token,
            t0,
            stop_reason=reason,  # type: ignore[arg-type]
            error=reason,
            db=env.analytics_db,
        )
        assert term_s.status == "failed"
        assert term_s.error_code == "source_incomplete"
        assert term_s.fresh == 80 and term_s.expected == 200

    # (e) Lost lease -> owner terminal rejected (LostLeaseError), expire_stale_runs marks interrupted w/ provisional.
    acq_l = await acquire_run(
        SESSION_T, "codes:lost_lease", "cn", t0, win_end, 1800, db=env.analytics_db
    )
    assert acq_l.run_id and acq_l.run_token
    await begin_roster(
        acq_l.run_id, acq_l.run_token, 2, compute_roster_hash(members_200[:2]), t0, db=env.analytics_db
    )
    await append_roster_batch(acq_l.run_id, acq_l.run_token, members_200[:2], t0, db=env.analytics_db)
    await publish_roster(acq_l.run_id, acq_l.run_token, t0, db=env.analytics_db)
    t_expired = t0 + timedelta(seconds=120)
    with pytest.raises(LostLeaseError):
        await finish_run(acq_l.run_id, acq_l.run_token, t_expired, db=env.analytics_db)
    exp_ids = await expire_stale_runs(t_expired, db=env.analytics_db)
    assert acq_l.run_id in exp_ids
    async with env.analytics_db.analytics_session() as adb:
        row_l = await adb.get(DailyIndicatorRun, acq_l.run_id)
        assert row_l is not None and row_l.status == "interrupted" and row_l.provisional == 2


async def test_terminal_boundaries_no_ready_roster_long_lock_wait_and_inherited_roster(
    env: JobTestEnv,
) -> None:
    """Cover roster_not_ready, >90s lock wait w/ heartbeat renewal, 4m lock wait acquire, & T-62 M3."""
    t0 = _cn_utc(SESSION_T, 15, 43)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    # (1) Deadline before roster publish (no ready roster) -> failed / roster_not_ready (NEVER failed/timeout).
    acq_nr = await acquire_run(
        SESSION_T, "codes:no_ready_dl", "cn", t0, win_end, 1800, db=env.analytics_db
    )
    assert acq_nr.run_id and acq_nr.run_token
    term_nr = await finish_run(
        acq_nr.run_id, acq_nr.run_token, t0, stop_reason="timeout", db=env.analytics_db
    )
    assert term_nr.status == "failed" and term_nr.error_code == "roster_not_ready"

    # (2) >90s (25 min) scan lock wait WITHOUT ready roster:
    #     Holder C holds scan lock for 25 min; B acquires run, renews run lease every 30s
    #     (expire_stale_runs NEVER interrupts B), hits run_timeout_s=950 -> failed / scan_lock_timeout.
    await env.seed_user_and_instruments([("cn_stock", "600519.SH", "茅台")])
    holder_token = str(uuid4())
    clock_b = VirtualClock(t0)
    await acquire_lock(
        SCAN_LOCK_NAME, None, holder_token, t0, lease_seconds=1800, db=env.analytics_db
    )

    hb_renewals = [0]

    async def _sleep_with_hb_check(sec: float) -> None:
        clock_b.advance(sec)
        hb_renewals[0] += 1
        # Verify expire_stale_runs mid-wait (well past 90s!) NEVER interrupts B while B's heartbeat runs!
        if (clock_b.now() - t0).total_seconds() >= 120:
            async with env.analytics_db.analytics_session() as adb:
                b_row = (
                    await adb.execute(
                        select(DailyIndicatorRun).where(
                            DailyIndicatorRun.session_date == SESSION_T,
                            DailyIndicatorRun.scope_key == "code:cn_stock:600519.SH",
                        )
                    )
                ).scalar_one_or_none()
                if b_row is not None and b_row.status == "running":
                    expired = await expire_stale_runs(clock_b.now(), db=env.analytics_db)
                    assert b_row.run_id not in expired
        await asyncio.sleep(0)

    async with env.primary_sm() as db:
        with pytest.raises(IndicatorScanFailed) as exc_lock:
            await run_daily_indicators_scan(
                env.make_ctx(db),
                None,
                code="600519.SH",
                scope_type="cn_stock",
                retry_rounds=1,
                retry_interval_s=600,
                run_timeout_s=950,
                now_fn=clock_b.now,
                sleep_fn=_sleep_with_hb_check,
                analytics_db=env.analytics_db,
                shared_limiter=env.limiter,
                lock_poll_interval_s=30.0,
                heartbeat_interval_s=3600.0,
            )
    assert exc_lock.value.error_code == "scan_lock_timeout"
    assert hb_renewals[0] >= 5

    # (3) 4-minute lock wait then acquires atomic dual lease cleanly!
    clock_4m = VirtualClock(t0)
    await release_lock(SCAN_LOCK_NAME, None, holder_token, t0, db=env.analytics_db)
    holder_4m = str(uuid4())
    await acquire_lock(
        SCAN_LOCK_NAME, None, holder_4m, t0, lease_seconds=240, db=env.analytics_db
    )
    bench = _bench_frames(SESSION_T)
    stock_df = _make_bars(SESSION_T, base_close=100.0)

    async def _sleep_4m(sec: float) -> None:
        clock_4m.advance(sec)
        async with env.analytics_db.analytics_session() as adb:
            row = (
                await adb.execute(
                    select(DailyIndicatorRun).where(
                        DailyIndicatorRun.session_date == SESSION_T,
                        DailyIndicatorRun.scope_key == "code:cn_stock:000001.SZ",
                    )
                )
            ).scalar_one_or_none()
            if row is not None and row.status == "running" and row.run_token:
                await heartbeat(
                    row.run_id, row.run_token, clock_4m.now(), holding_lock=False, db=env.analytics_db
                )
        await asyncio.sleep(0)

    async with env.primary_sm() as db:
        r_4m = await run_daily_indicators_scan(
            env.make_ctx(db),
            None,
            code="000001.SZ",
            scope_type="cn_stock",
            retry_rounds=1,
            retry_interval_s=600,
            run_timeout_s=1800,
            now_fn=clock_4m.now,
            sleep_fn=_sleep_4m,
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
            provider_factory=lambda **kw: FakeScanProvider(
                lambda codes: {c: bench.get(c, stock_df) for c in codes},
                **kw,
            ),
            lock_poll_interval_s=60.0,
            heartbeat_interval_s=3600.0,
        )
    assert r_4m["state"]["status"] == "complete"

    # (4) T-62 M3: Inherited ready roster (200 members, 80 fresh) + crash A (both leases expire) ->
    #     C on another scope holds scan lock >90s (25 min) -> B takes over, renews run lease while
    #     waiting >90s -> hits deadline -> MUST be failed / source_incomplete (NOT scan_lock_timeout/unreconciled)!
    members_200 = _make_200_members()
    t_a = _cn_utc(SESSION_T, 15, 43)
    acq_a = await acquire_run(
        SESSION_T, "scope:cn_stock:catalogue", "cn", t_a, win_end, 1800, db=env.analytics_db
    )
    assert acq_a.run_id and acq_a.run_token
    lk_a = await acquire_lock(SCAN_LOCK_NAME, acq_a.run_id, acq_a.run_token, t_a, db=env.analytics_db)
    assert lk_a.acquired
    await begin_roster(
        acq_a.run_id, acq_a.run_token, 200, compute_roster_hash(members_200), t_a, db=env.analytics_db
    )
    await append_roster_batch(acq_a.run_id, acq_a.run_token, members_200, t_a, db=env.analytics_db)
    await publish_roster(acq_a.run_id, acq_a.run_token, t_a, db=env.analytics_db)
    await upsert_indicators(
        acq_a.run_id,
        acq_a.run_token,
        [_dummy_row(m.code, t_a) for m in members_200[:80]],
        t_a,
        db=env.analytics_db,
    )
    # A crashes: 120s later BOTH A's run lease AND scan lock expired together!
    t_b0 = t_a + timedelta(seconds=120)
    # Third run C on another scope takes scan lock and holds it for 25 min!
    acq_c = await acquire_run(
        SESSION_T, "scope:other:catalogue", "cn", t_b0, win_end, 3600, db=env.analytics_db
    )
    assert acq_c.run_id and acq_c.run_token
    lk_c = await acquire_lock(
        SCAN_LOCK_NAME, acq_c.run_id, acq_c.run_token, t_b0, lease_seconds=1500, db=env.analytics_db
    )
    assert lk_c.acquired

    # B takes over scope:cn_stock:catalogue (inheriting A's ready 200-member roster!).
    # Use REAL asyncio.sleep (NO custom sleep_fn, so hb_tick_fn is None!) so ONLY
    # the real production `_heartbeat_loop` task drives B's lease renewals across the
    # >90s virtual wait (~0.8s wall clock). Stubbing `_heartbeat_loop` to a no-op fails!
    clock_t62 = VirtualClock(t_b0)
    b_max_lease: list[datetime] = []
    stop_ticker = asyncio.Event()

    async def _contender_c_ticker() -> None:
        while not stop_ticker.is_set():
            await asyncio.sleep(0.025)
            clock_t62.advance(25.0)
            # Renew ONLY contender C's dual lease; NEVER renew B!
            await heartbeat(
                acq_c.run_id,
                acq_c.run_token,
                clock_t62.now(),
                holding_lock=True,
                db=env.analytics_db,
            )
            if (clock_t62.now() - t_b0).total_seconds() >= 120:
                async with env.analytics_db.analytics_session() as adb:
                    row_b = await adb.get(DailyIndicatorRun, acq_a.run_id)
                    if (
                        row_b is not None
                        and row_b.status == "running"
                        and row_b.lease_until is not None
                    ):
                        b_max_lease.append(row_b.lease_until)
                        expired = await expire_stale_runs(clock_t62.now(), db=env.analytics_db)
                        assert acq_a.run_id not in expired

    ticker_task = asyncio.create_task(_contender_c_ticker())
    try:
        async with env.primary_sm() as db:
            with pytest.raises(IndicatorScanFailed) as exc_t62:
                await run_daily_indicators_scan(
                    env.make_ctx(db),
                    None,
                    scope_type="cn_stock",
                    retry_rounds=1,
                    retry_interval_s=600,
                    run_timeout_s=950,
                    now_fn=clock_t62.now,
                    analytics_db=env.analytics_db,
                    shared_limiter=env.limiter,
                    lock_poll_interval_s=0.02,
                    heartbeat_interval_s=0.012,
                )
    finally:
        stop_ticker.set()
        await ticker_task
    assert exc_t62.value.error_code == "source_incomplete"
    # Verify production _heartbeat_loop actually advanced B's lease far beyond the initial 90s!
    assert b_max_lease and max(b_max_lease) > t_b0 + timedelta(seconds=300)
    async with env.analytics_db.analytics_session() as adb:
        final_b = await adb.get(DailyIndicatorRun, acq_a.run_id)
        assert final_b is not None
        assert final_b.status == "failed"
        assert final_b.error_code == "source_incomplete"

    # (5) Inherited ready roster lock-wait timeout when all reconciled -> complete / timeout,
    #     and when >=50% fresh with provisional -> unreconciled / timeout!
    t_rec = t_a + timedelta(minutes=15)
    acq_ok = await acquire_run(
        SESSION_T, "codes:inh_reconciled", "cn", t_rec, win_end, 1800, db=env.analytics_db
    )
    assert acq_ok.run_id and acq_ok.run_token
    await begin_roster(
        acq_ok.run_id, acq_ok.run_token, 2, compute_roster_hash(members_200[:2]), t_rec, db=env.analytics_db
    )
    await append_roster_batch(acq_ok.run_id, acq_ok.run_token, members_200[:2], t_rec, db=env.analytics_db)
    await publish_roster(acq_ok.run_id, acq_ok.run_token, t_rec, db=env.analytics_db)
    # Re-read same fp at +15m so both rows are reconciled (finality=1)!
    await upsert_indicators(
        acq_ok.run_id,
        acq_ok.run_token,
        [_dummy_row(m.code, t_rec) for m in members_200[:2]],
        t_rec,
        db=env.analytics_db,
    )
    term_rec = await finish_run(
        acq_ok.run_id,
        acq_ok.run_token,
        t_rec,
        stop_reason="timeout",
        lock_wait_timed_out=True,
        db=env.analytics_db,
    )
    assert term_rec.status == "complete" and term_rec.error_code == "timeout"

    # Exact 17:59:59 vs 18:00:00 first-read finality boundary!
    t_175959 = _cn_utc(SESSION_T, 17, 59, 59)
    t_180000 = _cn_utc(SESSION_T, 18, 0, 0)
    acq_eb = await acquire_run(
        SESSION_T, "codes:exact_1800", "cn", t_175959, win_end, 1800, db=env.analytics_db
    )
    assert acq_eb.run_id and acq_eb.run_token
    await upsert_indicators(
        acq_eb.run_id,
        acq_eb.run_token,
        [_dummy_row("609991.SH", t_175959), _dummy_row("609992.SH", t_180000)],
        t_180000,
        db=env.analytics_db,
    )
    async with env.analytics_db.analytics_session() as adb:
        r_before = (
            await adb.execute(
                select(DailyIndicator).where(
                    DailyIndicator.session_date == SESSION_T, DailyIndicator.code == "609991.SH"
                )
            )
        ).scalar_one()
        r_at = (
            await adb.execute(
                select(DailyIndicator).where(
                    DailyIndicator.session_date == SESSION_T, DailyIndicator.code == "609992.SH"
                )
            )
        ).scalar_one()
        assert r_before.finality == FINALITY_PROVISIONAL
        assert r_at.finality == FINALITY_VERIFIED


# ================================ 3. Retry intents, sweeper & adversarial M3


async def _seed_unreconciled_run(
    env: JobTestEnv,
    *,
    job: ScheduledJob,
    scope_key: str,
    code: str = "600519.SH",
    t: datetime | None = None,
) -> int:
    t0 = t or _cn_utc(SESSION_T, 15, 43)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    acq = await acquire_run(
        SESSION_T,
        scope_key,
        "cn",
        t0,
        win_end,
        3600,
        job_id=job.id,
        job_fingerprint=job_fingerprint(job),
        db=env.analytics_db,
    )
    assert acq.run_id and acq.run_token
    m = RosterMember("cn_stock", code, "SSE")
    await begin_roster(
        acq.run_id, acq.run_token, 1, compute_roster_hash([m]), t0, db=env.analytics_db
    )
    await append_roster_batch(acq.run_id, acq.run_token, [m], t0, db=env.analytics_db)
    await publish_roster(acq.run_id, acq.run_token, t0, db=env.analytics_db)
    await upsert_indicators(
        acq.run_id, acq.run_token, [_dummy_row(code, t0)], t0, db=env.analytics_db
    )
    term = await finish_run(acq.run_id, acq.run_token, t0, db=env.analytics_db)
    assert term.status == "unreconciled"
    return acq.run_id


async def test_sweeper_lifecycle_concurrency_recovery_cross_midnight_and_incarnation(
    env: JobTestEnv,
) -> None:
    """Sweeper concurrency, idempotency, post-retired seq=2, recovery, expiry, cross-midnight & incarnation."""
    t0 = _cn_utc(SESSION_T, 15, 50)
    async with env.primary_sm() as db:
        job = ScheduledJob(
            name="daily-rec",
            job_name=JOB_NAME,
            code="600519.SH",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"times": ["15:43"]},
            params={"scope_type": "cn_stock"},
            channels=[],
            enabled=True,
        )
        db.add(job)
        await db.commit()
        await db.refresh(job)

    run_id = await _seed_unreconciled_run(
        env, job=job, scope_key="code:cn_stock:600519.SH", t=t0
    )

    # Idempotent create_intent while open.
    fp = job_fingerprint(job)
    assert fp is not None
    i1 = await create_intent(
        run_id, SESSION_T, "code:cn_stock:600519.SH", "reconcile", job.id, fp, t0, db=env.analytics_db
    )
    i1_dup = await create_intent(
        run_id, SESSION_T, "code:cn_stock:600519.SH", "reconcile", job.id, fp, t0, db=env.analytics_db
    )
    assert i1 is not None and i1_dup is None

    # Two concurrent sweepers: hold lock externally -> second sweeper skips (lock_busy).
    dispatched: list[IntentOrigin] = []

    class _Mgr:
        def __init__(self, allow: bool = True) -> None:
            self.allow = allow

        def run_now(self, j: ScheduledJob, origin: Any = None) -> bool:
            if not self.allow:
                return False
            if isinstance(origin, IntentOrigin):
                dispatched.append(origin)
            return True

    ext_tok = str(uuid4())
    await acquire_lock("retry_sweeper", None, ext_tok, t0, db=env.analytics_db)
    sw_blocked = RetrySweeper(_Mgr(), primary_session_factory=env.primary_sm, analytics_db=env.analytics_db)
    r_blk = await sw_blocked.run_once(now=t0)
    assert r_blk.skipped and r_blk.skip_reason == "lock_busy" and dispatched == []
    await release_lock("retry_sweeper", None, ext_tok, t0, db=env.analytics_db)

    # User one-shot already queued -> run_now returns False -> reverts to pending, run_requested_at untouched!
    sw_dedup = RetrySweeper(
        _Mgr(allow=False), primary_session_factory=env.primary_sm, analytics_db=env.analytics_db
    )
    r_dd = await sw_dedup.run_once(now=t0)
    assert r_dd.reverted_on_dedupe == 1 and r_dd.dispatched == 0
    async with env.primary_sm() as db:
        j_check = await db.get(ScheduledJob, job.id)
        assert j_check is not None and j_check.run_requested_at is None
    async with env.analytics_db.analytics_session() as adb:
        i_row = await adb.get(DailyIndicatorRetryIntent, i1.intent_id)
        assert i_row is not None and i_row.state == "pending" and i_row.dispatch_token is None

    # Now dispatch succeeds -> state='dispatching'; never claimed for >10 min -> reverts to pending (no count!).
    sw = RetrySweeper(_Mgr(allow=True), primary_session_factory=env.primary_sm, analytics_db=env.analytics_db)
    r_disp = await sw.run_once(now=t0)
    assert r_disp.dispatched == 1 and len(dispatched) == 1
    origin_a = dispatched[0]

    # Run sweeper 11 minutes later -> stale dispatch A reverted to pending & re-dispatched as token B!
    t_11m = t0 + timedelta(minutes=11)
    r_recov = await sw.run_once(now=t_11m)
    assert r_recov.reverted_stale_dispatches == 1 and r_recov.dispatched == 1 and len(dispatched) == 2
    origin_b = dispatched[1]
    assert origin_b.dispatch_token != origin_a.dispatch_token
    async with env.analytics_db.analytics_session() as adb:
        r_cnt = await adb.get(DailyIndicatorRun, run_id)
        assert r_cnt is not None and r_cnt.reconcile_runs == 0  # Still 0 until claimed!

    # Claim token B via acquire_run, then simulate crash (expire lease) -> sweeper marks abandoned & writes seq=2!
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    acq_claim = await acquire_run(
        SESSION_T,
        "code:cn_stock:600519.SH",
        "cn",
        t_11m,
        win_end,
        3600,
        job_id=job.id,
        job_fingerprint=fp,
        intent=origin_b,
        db=env.analytics_db,
    )
    assert acq_claim.outcome == "acquired"
    # Post-lease-loss consume fails with LostLeaseError -> intent stays claimed -> sweeper marks abandoned + seq=2!
    t_crash = t_11m + timedelta(minutes=3)
    with pytest.raises(LostLeaseError):
        await finish_run(
            acq_claim.run_id,  # type: ignore[arg-type]
            acq_claim.run_token,  # type: ignore[arg-type]
            t_crash,
            intent_id=origin_b.intent_id,
            db=env.analytics_db,
        )
    r_ab = await sw.run_once(now=t_crash)
    assert r_ab.abandoned_claims == 1 and r_ab.regenerated_intents == 1
    async with env.analytics_db.analytics_session() as adb:
        old_i = await adb.get(DailyIndicatorRetryIntent, i1.intent_id)
        all_i = (
            await adb.execute(
                select(DailyIndicatorRetryIntent)
                .where(DailyIndicatorRetryIntent.run_id == run_id)
                .order_by(DailyIndicatorRetryIntent.seq.asc())
            )
        ).scalars().all()
        assert old_i is not None and old_i.state == "abandoned"
        assert [x.seq for x in all_i] == [1, 2]

    # Cross-midnight intent (next day 00:05): skipped BEFORE acquire_run & rejected by token fence!
    origin_mid = dispatched[-1]
    t_next_day = _cn_utc(date(2026, 4, 21), 0, 5)
    async with env.primary_sm() as db:
        mid_res = await run_daily_indicators_scan(
            env.make_ctx(db, origin=origin_mid, job_id=job.id),
            None,
            code="600519.SH",
            scope_type="cn_stock",
            now_fn=lambda: t_next_day,
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
        )
    assert mid_res["payload"] is None and mid_res["state"]["skipped"] == "intent_scope_mismatch"
    async with env.analytics_db.analytics_session() as adb:
        i_mid = await adb.get(DailyIndicatorRetryIntent, origin_mid.intent_id)
        assert i_mid is not None and i_mid.state == "rejected" and i_mid.reject_reason == "intent_scope_mismatch"

    # Window close -> pending intents expired!
    i_exp = await create_intent(
        run_id, SESSION_T, "code:cn_stock:600519.SH", "reconcile", job.id, fp, t_crash, db=env.analytics_db
    )
    assert i_exp is not None
    r_exp = await sw.run_once(now=t_next_day)
    assert r_exp.expired_intents >= 1
    async with env.analytics_db.analytics_session() as adb:
        i_e = await adb.get(DailyIndicatorRetryIntent, i_exp.intent_id)
        assert i_e is not None and i_e.state == "expired"

    # Same-second delete & recreate reusing exact id with identical params -> incarnation differs ->
    # pre-dispatch sweeper marks rejected / job_changed and does NOT dispatch!
    i_inc = await create_intent(
        run_id, SESSION_T, "code:cn_stock:600519.SH", "reconcile", job.id, fp, t_crash, db=env.analytics_db
    )
    assert i_inc is not None
    orig_id = job.id
    async with env.primary_sm() as db:
        await db.execute(text("DELETE FROM scheduled_jobs WHERE id = :id"), {"id": orig_id})
        rebuilt = ScheduledJob(
            id=orig_id,
            name=job.name,
            job_name=job.job_name,
            code=job.code,
            frequency=job.frequency,
            trigger_kind=job.trigger_kind,
            trigger_params=dict(job.trigger_params),
            params=dict(job.params),
            channels=[],
            enabled=True,
            created_at=job.created_at,
        )
        db.add(rebuilt)
        await db.commit()
    dispatched_before = len(dispatched)
    r_inc = await sw.run_once(now=t_crash)
    assert len(dispatched) == dispatched_before and r_inc.rejected >= 1
    async with env.analytics_db.analytics_session() as adb:
        i_inc_row = await adb.get(DailyIndicatorRetryIntent, i_inc.intent_id)
        assert i_inc_row is not None and i_inc_row.state == "rejected" and i_inc_row.reject_reason == "job_changed"


async def test_adversarial_stale_token_vs_redispatch_claim_invalidation_and_group_recreate(
    env: JobTestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale token A vs re-dispatched token B; A while pending; claim-time rollback; group recreated."""
    t0 = _cn_utc(SESSION_T, 15, 50)
    async with env.primary_sm() as db:
        job = ScheduledJob(
            name="stale-tok-job",
            job_name=JOB_NAME,
            code="600519.SH",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"times": ["15:43"]},
            params={"scope_type": "cn_stock"},
            channels=[],
            enabled=True,
        )
        db.add(job)
        await db.commit()
        await db.refresh(job)

    run_id = await _seed_unreconciled_run(env, job=job, scope_key="code:cn_stock:600519.SH", t=t0)
    fp = job_fingerprint(job)
    assert fp is not None
    intent = await create_intent(
        run_id, SESSION_T, "code:cn_stock:600519.SH", "reconcile", job.id, fp, t0, db=env.analytics_db
    )
    assert intent is not None

    tok_a = await mark_dispatching(intent.intent_id, t0, db=env.analytics_db)
    assert tok_a is not None
    origin_a = IntentOrigin(
        intent.intent_id, tok_a, job.id, fp, SESSION_T, "code:cn_stock:600519.SH", "reconcile"
    )

    # Revert A after 10 min -> intent is now `pending`!
    from app.crud.daily_indicator import revert_to_pending

    assert await revert_to_pending(intent.intent_id, tok_a, db=env.analytics_db)

    # Wire runner.py to use our disposable primary + analytics DBs.
    monkeypatch.setattr("app.services.scheduler.runner.async_session", env.primary_sm)
    monkeypatch.setattr("app.core.analytics_db._default_db", env.analytics_db)

    handler_calls = [0]
    from app.services.scheduler.registry import job_registry

    orig_spec = job_registry.get(JOB_NAME)

    async def _spy_fn(*args: Any, **kwargs: Any) -> dict[str, Any]:
        handler_calls[0] += 1
        return {"state": {}, "payload": None}

    monkeypatch.setitem(
        job_registry._jobs, JOB_NAME, dataclasses.replace(orig_spec, fn=_spy_fn)
    )
    rt = JobRuntime(kline=env.kline, settings=env.settings)

    # (a) Stale A starts while intent is `pending` -> skipped / intent_mismatch, handler NOT called, pending intact!
    await run_job(job.id, rt, origin=origin_a)
    assert handler_calls[0] == 0
    async with env.analytics_db.analytics_session() as adb:
        row_p = await adb.get(DailyIndicatorRetryIntent, intent.intent_id)
        assert row_p is not None and row_p.state == "pending"

    # (b) Re-dispatch as token B -> stale A runs -> skipped / intent_mismatch, B stays `dispatching`!
    tok_b = await mark_dispatching(intent.intent_id, t0 + timedelta(minutes=11), db=env.analytics_db)
    assert tok_b is not None and tok_b != tok_a
    await run_job(job.id, rt, origin=origin_a)
    assert handler_calls[0] == 0
    async with env.analytics_db.analytics_session() as adb:
        row_b = await adb.get(DailyIndicatorRetryIntent, intent.intent_id)
        assert row_b is not None and row_b.state == "dispatching" and row_b.dispatch_token == tok_b

    # (c) Stale A fails only at claim time (reverted between runner check & acquire_run) ->
    #     rollback, attempts unchanged, zero normal scan!
    async with env.analytics_db.analytics_session() as adb:
        attempts_before = (await adb.get(DailyIndicatorRun, run_id)).attempts  # type: ignore[union-attr]
    async with env.primary_sm() as db:
        stale_res = await run_daily_indicators_scan(
            env.make_ctx(db, origin=origin_a, job_id=job.id),
            None,
            code="600519.SH",
            scope_type="cn_stock",
            now_fn=lambda: t0 + timedelta(minutes=12),
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
        )
    assert stale_res["state"]["status"] == "intent_stale"
    async with env.analytics_db.analytics_session() as adb:
        assert (await adb.get(DailyIndicatorRun, run_id)).attempts == attempts_before  # type: ignore[union-attr]

    # (d) Post-enqueue param change / job replacement -> runner records skipped / intent_mismatch & rejects B!
    origin_b = IntentOrigin(
        intent.intent_id, tok_b, job.id, fp, SESSION_T, "code:cn_stock:600519.SH", "reconcile"
    )
    async with env.primary_sm() as db:
        j_edit = await db.get(ScheduledJob, job.id)
        assert j_edit is not None
        j_edit.params = {"scope_type": "cn_stock", "max_rpm": 30}
        await db.commit()
    await run_job(job.id, rt, origin=origin_b)
    assert handler_calls[0] == 0
    async with env.analytics_db.analytics_session() as adb:
        row_rej = await adb.get(DailyIndicatorRetryIntent, intent.intent_id)
        assert row_rej is not None and row_rej.state == "rejected" and row_rej.reject_reason == "intent_mismatch"

    # (e) Group deleted & recreated reusing same group.id (new uuid) -> scope_key mismatch -> skipped!
    user = await env.seed_user_and_instruments([("cn_stock", "000001.SZ", "平安")], username="grp_u")
    async with env.primary_sm() as db:
        g1 = Group(user_id=user.id, type="cn_stock", name="G1", uuid=str(uuid4()))
        db.add(g1)
        await db.commit()
        gid = g1.id
        old_uuid = g1.uuid
        assert old_uuid is not None
    async with env.primary_sm() as db:
        await db.execute(text("DELETE FROM groups WHERE id = :id"), {"id": gid})
        await db.commit()
    async with env.primary_sm() as db:
        g2 = Group(id=gid, user_id=user.id, type="cn_stock", name="G1", uuid=str(uuid4()))
        db.add(g2)
        await db.commit()
    g_intent = await create_intent(
        run_id + 99, SESSION_T, f"group:{old_uuid}", "reconcile", job.id, fp, t0, db=env.analytics_db
    )
    assert g_intent is not None
    g_tok = await mark_dispatching(g_intent.intent_id, t0, db=env.analytics_db)
    assert g_tok is not None
    g_origin = IntentOrigin(
        g_intent.intent_id, g_tok, job.id, fp, SESSION_T, f"group:{old_uuid}", "reconcile"
    )
    async with env.primary_sm() as db:
        g_res = await run_daily_indicators_scan(
            env.make_ctx(db, origin=g_origin, job_id=job.id),
            None,
            group_id=gid,
            now_fn=lambda: t0,
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
        )
    assert g_res["state"]["skipped"] == "intent_scope_mismatch"
    async with env.analytics_db.analytics_session() as adb:
        gi_row = await adb.get(DailyIndicatorRetryIntent, g_intent.intent_id)
        assert gi_row is not None and gi_row.state == "rejected"


async def test_adversarial_intent_busy_retry_expired_eligibility_cap_and_post_retired_regen(
    env: JobTestEnv,
) -> None:
    """T-58 / T-62 M3: temporary busy -> pending -> retry; expired eligibility -> retired; cap=3 -> retired; seq 2 after retired."""
    t0 = _cn_utc(SESSION_T, 15, 50)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    async with env.primary_sm() as db:
        job = ScheduledJob(
            name="busy-elig-job",
            job_name=JOB_NAME,
            code="600519.SH",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"times": ["15:43"]},
            params={"scope_type": "cn_stock"},
            channels=[],
            enabled=True,
        )
        db.add(job)
        await db.commit()
        await db.refresh(job)
    fp = job_fingerprint(job)
    assert fp is not None

    run_id = await _seed_unreconciled_run(env, job=job, scope_key="code:cn_stock:600519.SH", t=t0)
    i1 = await create_intent(
        run_id, SESSION_T, "code:cn_stock:600519.SH", "reconcile", job.id, fp, t0, db=env.analytics_db
    )
    assert i1 is not None
    tok1 = await mark_dispatching(i1.intent_id, t0, db=env.analytics_db)
    assert tok1 is not None
    origin1 = IntentOrigin(i1.intent_id, tok1, job.id, fp, SESSION_T, "code:cn_stock:600519.SH", "reconcile")

    # (1) Scheduled run takes active lease on same (T, scope_key) -> intent run sees temporary busy ->
    #     reverts to pending (NEVER retired), 0 admissions, 0 HTTP, ledger & counts untouched!
    sched = await acquire_run(
        SESSION_T, "code:cn_stock:600519.SH", "cn", t0, win_end, 3600, db=env.analytics_db
    )
    assert sched.outcome == "acquired" and sched.run_id and sched.run_token
    async with env.primary_sm() as db:
        busy_res = await run_daily_indicators_scan(
            env.make_ctx(db, origin=origin1, job_id=job.id),
            None,
            code="600519.SH",
            scope_type="cn_stock",
            now_fn=lambda: t0 + timedelta(seconds=5),
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
        )
    assert busy_res["state"]["status"] == "busy"
    async with env.analytics_db.analytics_session() as adb:
        i1_after = await adb.get(DailyIndicatorRetryIntent, i1.intent_id)
        r_after = await adb.get(DailyIndicatorRun, run_id)
        assert i1_after is not None and i1_after.state == "pending"
        assert r_after is not None and r_after.reconcile_runs == 0

    # Sweeper also skips while active lease held -> intent stays pending!
    dispatched: list[IntentOrigin] = []

    class _Mgr:
        def run_now(self, j: ScheduledJob, origin: Any = None) -> bool:
            if isinstance(origin, IntentOrigin):
                dispatched.append(origin)
            return True

    sw = RetrySweeper(_Mgr(), primary_session_factory=env.primary_sm, analytics_db=env.analytics_db)
    r_sw_busy = await sw.run_once(now=t0 + timedelta(seconds=10))
    assert r_sw_busy.deferred_busy == 1 and dispatched == []

    # Scheduled run ends `unreconciled` -> next sweeper round dispatches & claims!
    await finish_run(sched.run_id, sched.run_token, t0 + timedelta(seconds=20), db=env.analytics_db)
    r_sw_ok = await sw.run_once(now=t0 + timedelta(seconds=25))
    assert r_sw_ok.dispatched == 1 and len(dispatched) == 1

    # Now scheduled run finishes as `complete` -> claiming dispatched intent retires it (`not_eligible`)!
    t_rec = t0 + timedelta(minutes=12)
    sched2 = await acquire_run(
        SESSION_T, "code:cn_stock:600519.SH", "cn", t_rec, win_end, 3600, db=env.analytics_db
    )
    assert sched2.run_id and sched2.run_token
    await upsert_indicators(
        sched2.run_id, sched2.run_token, [_dummy_row("600519.SH", t_rec)], t_rec, db=env.analytics_db
    )
    term_comp = await finish_run(sched2.run_id, sched2.run_token, t_rec, db=env.analytics_db)
    assert term_comp.status == "complete"

    async with env.primary_sm() as db:
        ret_res = await run_daily_indicators_scan(
            env.make_ctx(db, origin=dispatched[0], job_id=job.id),
            None,
            code="600519.SH",
            scope_type="cn_stock",
            now_fn=lambda: t_rec + timedelta(seconds=5),
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
        )
    assert ret_res["state"]["status"] == "intent_retired"
    assert ret_res["state"]["reason"] == "not_eligible"
    async with env.analytics_db.analytics_session() as adb:
        assert (await adb.get(DailyIndicatorRun, run_id)).reconcile_runs == 0  # type: ignore[union-attr]

    # (2) Post-retired regeneration: seq=1 is `retired`, ledger becomes `unreconciled` again -> seq=2 created!
    i2 = await create_intent(
        run_id, SESSION_T, "code:cn_stock:600519.SH", "reconcile", job.id, fp, t_rec, db=env.analytics_db
    )
    assert i2 is not None and i2.seq == 2

    # (3) Cap reached (reconcile_runs=3): pre-dispatch sweeper retires pending -> retired (not dispatched);
    #     post-dispatch claim retires cap_reached!
    async with env.analytics_db.analytics_session() as adb:
        await adb.execute(
            update(DailyIndicatorRun)
            .where(DailyIndicatorRun.run_id == run_id)
            .values(status="unreconciled", reconcile_runs=3)
        )
        await adb.commit()
    dispatched.clear()
    r_cap_pre = await sw.run_once(now=t_rec + timedelta(seconds=10))
    assert r_cap_pre.retired >= 1 and dispatched == []

    i3 = await create_intent(
        run_id, SESSION_T, "code:cn_stock:600519.SH", "reconcile", job.id, fp, t_rec, db=env.analytics_db
    )
    assert i3 is not None and i3.seq == 3
    tok3 = await mark_dispatching(i3.intent_id, t_rec, db=env.analytics_db)
    assert tok3 is not None
    orig3 = IntentOrigin(i3.intent_id, tok3, job.id, fp, SESSION_T, "code:cn_stock:600519.SH", "reconcile")
    async with env.primary_sm() as db:
        cap_res = await run_daily_indicators_scan(
            env.make_ctx(db, origin=orig3, job_id=job.id),
            None,
            code="600519.SH",
            scope_type="cn_stock",
            now_fn=lambda: t_rec + timedelta(seconds=15),
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
        )
    assert cap_res["state"]["status"] == "intent_retired" and cap_res["state"]["reason"] == "cap_reached"

    # (4) Expired verify eligibility: verify intent queued -> scheduled run sets verified_at -> claim retires!
    t_1805 = _cn_utc(SESSION_T, 18, 5)
    iv = await create_intent(
        run_id, SESSION_T, "code:cn_stock:600519.SH", "verify", job.id, fp, t_1805, db=env.analytics_db
    )
    assert iv is not None
    tok_v = await mark_dispatching(iv.intent_id, t_1805, db=env.analytics_db)
    assert tok_v is not None
    async with env.analytics_db.analytics_session() as adb:
        await adb.execute(
            update(DailyIndicatorRun)
            .where(DailyIndicatorRun.run_id == run_id)
            .values(status="complete", verified_at=t_1805)
        )
        await adb.commit()
    orig_v = IntentOrigin(iv.intent_id, tok_v, job.id, fp, SESSION_T, "code:cn_stock:600519.SH", "verify")
    async with env.primary_sm() as db:
        v_ret = await run_daily_indicators_scan(
            env.make_ctx(db, origin=orig_v, job_id=job.id),
            None,
            code="600519.SH",
            scope_type="cn_stock",
            now_fn=lambda: t_1805 + timedelta(seconds=5),
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
        )
    assert v_ret["state"]["status"] == "intent_retired" and v_ret["state"]["reason"] == "not_eligible"
    async with env.analytics_db.analytics_session() as adb:
        assert (await adb.get(DailyIndicatorRun, run_id)).verify_runs == 0  # type: ignore[union-attr]


# ================= 4. Manual/intent interleaving & incarnation fan-out chains


async def test_manual_and_intent_interleaving_and_cross_incarnation_flag_restore(
    env: JobTestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Intent-first/manual-second, manual-first/intent-second, beaten restore, & cross-incarnation restore."""
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    monkeypatch.setattr("app.scheduler.manager.async_session", env.primary_sm)
    monkeypatch.setattr("app.services.scheduler.runner.async_session", env.primary_sm)
    monkeypatch.setattr("app.core.analytics_db._default_db", env.analytics_db)

    t0 = _cn_utc(SESSION_T, 15, 50)
    async with env.primary_sm() as db:
        job = ScheduledJob(
            name="interleave-job",
            job_name=JOB_NAME,
            code="600519.SH",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"times": ["15:43"]},
            params={"scope_type": "cn_stock"},
            channels=[],
            enabled=True,
        )
        db.add(job)
        await db.commit()
        await db.refresh(job)
    fp = job_fingerprint(job)
    assert fp is not None
    run_id = await _seed_unreconciled_run(env, job=job, scope_key="code:cn_stock:600519.SH", t=t0)

    from app.services.scheduler.registry import job_registry

    orig_spec = job_registry.get(JOB_NAME)
    seen_origins: list[Any] = []

    async def _recording_fn(ctx: JobContext, state: Any, **kw: Any) -> dict[str, Any]:
        seen_origins.append(ctx.origin)
        return {"state": {}, "payload": None}

    monkeypatch.setitem(
        job_registry._jobs, JOB_NAME, dataclasses.replace(orig_spec, fn=_recording_fn)
    )

    sched = AsyncIOScheduler(timezone=CN_TZ)
    rt = JobRuntime(kline=env.kline, settings=env.settings)
    mgr = SchedulerManager(sched, rt)
    sw = RetrySweeper(mgr, primary_session_factory=env.primary_sm, analytics_db=env.analytics_db)

    # (1) Intent-first, manual-second: intent queues via run_now -> user writes run_requested_at ->
    #     reconcile leaves manual marker intact while intent is queued -> intent finishes ->
    #     next reconcile executes manual -> 2 JobRuns!
    await sw.run_once(now=t0)
    assert job.id in mgr._manual_queued

    req_ts = t0 + timedelta(seconds=1)
    async with env.primary_sm() as db:
        j = await db.get(ScheduledJob, job.id)
        assert j is not None
        j.run_requested_at = req_ts
        j.run_requested_by = "alice"
        j.run_requested_by_id = 1
        await db.commit()

    await mgr.reconcile()
    async with env.primary_sm() as db:
        j_kept = await db.get(ScheduledJob, job.id)
        assert j_kept is not None and j_kept.run_requested_at == req_ts  # Preserved!

    # Execute the queued intent one-shot directly, then reconcile again -> runs manual!
    shot_id = mgr._manual_queued[job.id]
    ap_job = sched.get_job(shot_id)
    assert ap_job is not None
    await mgr._run_manual(*ap_job.args)
    sched.remove_job(shot_id)

    await mgr.reconcile()
    shot_m = mgr._manual_queued[job.id]
    ap_m = sched.get_job(shot_m)
    assert ap_m is not None
    await mgr._run_manual(*ap_m.args)
    sched.remove_job(shot_m)

    assert len(seen_origins) == 2
    assert isinstance(seen_origins[0], IntentOrigin)
    assert isinstance(seen_origins[1], ManualOrigin)
    async with env.primary_sm() as db:
        jr_cnt = (
            await db.execute(select(func.count(JobRun.id)).where(JobRun.job_id == job.id))
        ).scalar_one()
        assert jr_cnt == 2

    # (2) Manual-first, intent-second: manual queued -> sweeper run_now returns False ->
    #     intent reverts to pending, manual unaffected!
    async with env.analytics_db.analytics_session() as adb:
        await adb.execute(
            update(DailyIndicatorRetryIntent)
            .where(DailyIndicatorRetryIntent.run_id == run_id)
            .values(state="pending", dispatch_token=None)
        )
        await adb.commit()
    assert mgr.run_now(job, origin=ManualOrigin(1, "alice", incarnation=job.incarnation)) is True
    sw_r2 = await sw.run_once(now=t0 + timedelta(seconds=20))
    assert sw_r2.reverted_on_dedupe == 1 and sw_r2.dispatched == 0
    mgr._manual_queued.pop(job.id, None)

    # (3) Reconcile claims marker, then beaten by intent (_fire_now returns False) ->
    #     restores marker with run_requested_at IS NULL fence, preserving a newer user flag!
    req_t1 = t0 + timedelta(seconds=30)
    req_t2 = t0 + timedelta(seconds=40)
    async with env.primary_sm() as db:
        j = await db.get(ScheduledJob, job.id)
        assert j is not None
        j.run_requested_at = req_t1
        j.run_requested_by = "alice"
        j.run_requested_by_id = 1
        await db.commit()

    monkeypatch.setattr(mgr, "_fire_now", lambda j, origin=None: False)
    await mgr.reconcile()
    async with env.primary_sm() as db:
        j_rest = await db.get(ScheduledJob, job.id)
        assert j_rest is not None and j_rest.run_requested_at == req_t1

    # Newer user flag written during race is NOT overwritten by restore CAS!
    def _write_newer_then_false(j: ScheduledJob, origin: Any = None) -> bool:
        conn = sqlite3.connect(env.primary_path)
        conn.execute(
            "UPDATE scheduled_jobs SET run_requested_at = ?, run_requested_by = 'bob' WHERE id = ?",
            (req_t2.isoformat(sep=" "), j.id),
        )
        conn.commit()
        conn.close()
        return False

    monkeypatch.setattr(mgr, "_fire_now", _write_newer_then_false)
    await mgr.reconcile()
    async with env.primary_sm() as db:
        j_newer = await db.get(ScheduledJob, job.id)
        assert j_newer is not None and j_newer.run_requested_by == "bob"

    # (4) Cross-incarnation flag restore (T-58 M3): reconcile claims U's flag -> job deleted &
    #     recreated on same id with new incarnation -> _fire_now returns False -> restore CAS
    #     affects 0 rows (new row has NULL run_requested_*) & old queued ManualOrigin -> job_replaced!
    old_inc = job.incarnation
    assert old_inc is not None
    req_t3 = t0 + timedelta(seconds=50)
    async with env.primary_sm() as db:
        j_prep = await db.get(ScheduledJob, job.id)
        assert j_prep is not None
        j_prep.run_requested_at = req_t3
        j_prep.run_requested_by = "carol"
        j_prep.run_requested_by_id = 3
        await db.commit()

    def _replace_job_then_false(j: ScheduledJob, origin: Any = None) -> bool:
        conn = sqlite3.connect(env.primary_path)
        conn.execute("DELETE FROM scheduled_jobs WHERE id = ?", (j.id,))
        conn.execute(
            "INSERT INTO scheduled_jobs (id, name, job_name, code, frequency, trigger_kind, "
            "trigger_params, params, channels, enabled, incarnation) "
            "VALUES (?, ?, ?, ?, '1d', 'fixed_time', '{\"times\":[\"15:43\"]}', "
            "'{\"scope_type\":\"cn_stock\"}', '[]', 1, ?)",
            (j.id, j.name, JOB_NAME, "600519.SH", str(uuid4())),
        )
        conn.commit()
        conn.close()
        return False

    monkeypatch.setattr(mgr, "_fire_now", _replace_job_then_false)
    await mgr.reconcile()
    async with env.primary_sm() as db:
        j_new = await db.get(ScheduledJob, job.id)
        assert j_new is not None
        assert j_new.incarnation != old_inc
        assert j_new.run_requested_at is None and j_new.run_requested_by is None

    # Queued old ManualOrigin(incarnation=old_inc) -> skipped / job_replaced!
    calls_before = len(seen_origins)
    await run_job(job.id, rt, origin=ManualOrigin(1, "alice", incarnation=old_inc))
    assert len(seen_origins) == calls_before
    async with env.primary_sm() as db:
        last_jr = (
            await db.execute(
                select(JobRun).where(JobRun.job_id == job.id).order_by(JobRun.id.desc()).limit(1)
            )
        ).scalar_one()
        assert last_jr.status == "skipped" and last_jr.error == "job_replaced"


async def test_parent_rebuilt_mid_handler_and_real_manual_and_intent_chains(
    env: JobTestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-58 & T-62 M3: mid-handler parent rebuild blocks fan-out; real manual chain uses child incarnation; IntentOrigin -> None."""
    from app.services.scheduler.registry import JobSpec, job_registry

    monkeypatch.setattr("app.services.scheduler.runner.async_session", env.primary_sm)
    monkeypatch.setattr("app.core.analytics_db._default_db", env.analytics_db)

    parent_events: list[Any] = []
    child_events: list[Any] = []
    rebuild_mid_handler = [False]
    parent_id_box = [0]

    async def _parent_fn(ctx: JobContext, state: Any, **kw: Any) -> dict[str, Any]:
        parent_events.append(ctx.origin)
        if rebuild_mid_handler[0]:
            # Delete & recreate parent on same id with brand-new incarnation MID-HANDLER!
            conn = sqlite3.connect(env.primary_path)
            conn.execute("DELETE FROM scheduled_jobs WHERE id = ?", (parent_id_box[0],))
            conn.execute(
                "INSERT INTO scheduled_jobs (id, name, job_name, code, frequency, trigger_kind, "
                "trigger_params, params, channels, enabled, incarnation) "
                "VALUES (?, 'P', '_test_chain_parent', NULL, '1d', 'fixed_time', "
                "'{\"times\":[\"15:43\"]}', '{}', '[]', 1, ?)",
                (parent_id_box[0], str(uuid4())),
            )
            conn.commit()
            conn.close()
        return {"state": {}, "payload": None}

    async def _child_fn(ctx: JobContext, state: Any, **kw: Any) -> dict[str, Any]:
        child_events.append(ctx.origin)
        return {"state": {}, "payload": None}

    if not job_registry.has("_test_chain_parent"):
        job_registry.register(JobSpec(name="_test_chain_parent", fn=_parent_fn, label="P", requires_code=False))
    else:
        monkeypatch.setitem(
            job_registry._jobs,
            "_test_chain_parent",
            dataclasses.replace(job_registry.get("_test_chain_parent"), fn=_parent_fn),
        )
    if not job_registry.has("_test_chain_child"):
        job_registry.register(JobSpec(name="_test_chain_child", fn=_child_fn, label="C", requires_code=False))
    else:
        monkeypatch.setitem(
            job_registry._jobs,
            "_test_chain_child",
            dataclasses.replace(job_registry.get("_test_chain_child"), fn=_child_fn),
        )

    async with env.primary_sm() as db:
        p = ScheduledJob(
            name="P",
            job_name="_test_chain_parent",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"times": ["15:43"]},
            params={},
            channels=[],
            enabled=True,
        )
        db.add(p)
        await db.flush()
        c = ScheduledJob(
            name="C",
            job_name="_test_chain_child",
            frequency="1d",
            trigger_kind="after_job",
            trigger_params={"parent_id": p.id},
            params={},
            channels=[],
            enabled=True,
        )
        db.add(c)
        await db.commit()
        await db.refresh(p)
        await db.refresh(c)
    parent_id_box[0] = p.id
    p_inc = p.incarnation
    c_inc = c.incarnation
    assert p_inc and c_inc

    queued_children: list[tuple[int, int, Any]] = []
    rt = JobRuntime(
        kline=env.kline,
        settings=env.settings,
        start_chained=lambda cid, depth, orig=None: queued_children.append((cid, depth, orig)),
    )

    # (1) Control: un-rebuilt ManualOrigin P(p1) -> queues C with ManualOrigin(U, incarnation=c1) & C runs!
    await run_job(p.id, rt, origin=ManualOrigin(7, "alice", incarnation=p_inc))
    assert len(queued_children) == 1
    cid, cdepth, c_orig = queued_children[0]
    assert cid == c.id and cdepth == 1
    assert isinstance(c_orig, ManualOrigin) and c_orig.user_id == 7 and c_orig.incarnation == c_inc
    await run_job(cid, rt, depth=cdepth, origin=c_orig)
    assert len(child_events) == 1

    # (2) 2-arg ManualOrigin(user_id, requested_by) works without incarnation check!
    queued_children.clear()
    await run_job(p.id, rt, origin=ManualOrigin(7, "alice"))
    assert len(queued_children) == 1

    # (3) Child C rebuilt after being queued -> skipped job_replaced & no further fan-out!
    child_calls_before = len(child_events)
    async with env.primary_sm() as db:
        await db.execute(
            update(ScheduledJob).where(ScheduledJob.id == c.id).values(incarnation=str(uuid4()))
        )
        await db.commit()
    await run_job(c.id, rt, depth=1, origin=c_orig)
    assert len(child_events) == child_calls_before

    # (4) Parent P rebuilt MID-HANDLER -> _fan_out_children re-SELECTs parent incarnation -> 0 children queued!
    queued_children.clear()
    rebuild_mid_handler[0] = True
    await run_job(p.id, rt, origin=ManualOrigin(7, "alice", incarnation=p_inc))
    assert queued_children == []
    rebuild_mid_handler[0] = False

    # (5) Queued old Parent P(p1) after P rebuilt -> skipped job_replaced, 0 children queued!
    parent_calls_before = len(parent_events)
    await run_job(p.id, rt, origin=ManualOrigin(7, "alice", incarnation=p_inc))
    assert len(parent_events) == parent_calls_before and queued_children == []

    # (6) IntentOrigin parent -> after_job child receives origin=None (NO ManualRunRefused!).
    t0 = _cn_utc(SESSION_T, 15, 50)
    async with env.primary_sm() as db:
        di_p = ScheduledJob(
            name="DI-Parent",
            job_name=JOB_NAME,
            code="600519.SH",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"times": ["15:43"]},
            params={"scope_type": "cn_stock"},
            channels=[],
            enabled=True,
        )
        db.add(di_p)
        await db.flush()
        di_c = ScheduledJob(
            name="DI-Child",
            job_name="_test_chain_child",
            frequency="1d",
            trigger_kind="after_job",
            trigger_params={"parent_id": di_p.id},
            params={},
            channels=[],
            enabled=True,
        )
        db.add(di_c)
        await db.commit()
        await db.refresh(di_p)
        await db.refresh(di_c)

    di_fp = job_fingerprint(di_p)
    assert di_fp is not None
    di_rid = await _seed_unreconciled_run(env, job=di_p, scope_key="code:cn_stock:600519.SH", t=t0)
    di_int = await create_intent(
        di_rid, SESSION_T, "code:cn_stock:600519.SH", "reconcile", di_p.id, di_fp, t0, db=env.analytics_db
    )
    assert di_int is not None
    di_tok = await mark_dispatching(di_int.intent_id, t0, db=env.analytics_db)
    assert di_tok is not None
    di_orig = IntentOrigin(
        di_int.intent_id, di_tok, di_p.id, di_fp, SESSION_T, "code:cn_stock:600519.SH", "reconcile"
    )
    monkeypatch.setitem(
        job_registry._jobs,
        JOB_NAME,
        dataclasses.replace(job_registry.get(JOB_NAME), fn=_parent_fn),
    )
    queued_children.clear()
    await run_job(di_p.id, rt, origin=di_orig)
    assert len(queued_children) == 1
    assert queued_children[0][0] == di_c.id and queued_children[0][2] is None


# ======== 5. Exchange roster, overrides (M2), leases, writes, maintenance & misc


def _make_exchange_df(sse_n: int, szse_n: int, bse_n: int = 0) -> pd.DataFrame:
    rows: list[dict[str, str]] = []
    for i in range(sse_n):
        rows.append({"code": f"60{i:04d}.SH", "name": f"SH{i}"})
    for i in range(szse_n):
        rows.append({"code": f"00{i:04d}.SZ", "name": f"SZ{i}"})
    for i in range(bse_n):
        rows.append({"code": f"83{i:04d}.BJ", "name": f"BJ{i}"})
    return pd.DataFrame(rows)


async def test_exchange_roster_floors_ratchet_override_non_rebound_and_concurrent_cas(
    env: JobTestEnv,
) -> None:
    """First-run floors, ratchet shrink, audited override, config non-rebound, M2 concurrent overrides & CAS."""
    bench = _bench_frames(SESSION_T)
    day1 = date(2026, 4, 20)
    day2 = date(2026, 4, 21)
    day3 = date(2026, 4, 22)
    day4 = date(2026, 4, 23)
    day5 = date(2026, 4, 24)

    async def _run_exchange(
        session_day: date,
        sse_n: int,
        szse_n: int,
        *,
        bse_n: int = 0,
        baseline: dict[str, dict[str, int]] | None = None,
        after_members_hook: Callable[[], Any] | None = None,
    ) -> dict[str, Any]:
        if baseline is not None:
            env.settings.daily_indicator_roster_baseline = baseline
        clock = VirtualClock(_cn_utc(session_day, 18, 5))
        day_limiter = SharedSlidingWindowRateLimiter(
            env.tmp_path / f"exch_rl_{session_day.isoformat()}.db",
            max_calls=5000,
            window=60.0,
            _clock=lambda: clock.now().timestamp(),
            _sleep=lambda s: clock.advance(s),
        )
        b_frames = _bench_frames(session_day)
        df_members = _make_exchange_df(sse_n, szse_n, bse_n=bse_n)

        def _get_members(group: str, *, source: str = "tickflow") -> pd.DataFrame:
            if after_members_hook is not None:
                after_members_hook()
            return df_members

        # Return empty member klines quickly so test focuses on roster validation & publish speed.
        def _prov_factory(**kw: Any) -> FakeScanProvider:
            return FakeScanProvider(
                lambda codes: {c: b_frames[c] for c in codes if c in b_frames}, **kw
            )

        async with env.primary_sm() as db:
            return await run_daily_indicators_scan(
                env.make_ctx(db),
                None,
                scope_type="cn_stock",
                universe_source="exchange",
                retry_rounds=1,
                now_fn=clock.now,
                sleep_fn=clock.sleep,
                analytics_db=env.analytics_db,
                shared_limiter=day_limiter,
                provider_factory=_prov_factory,
                get_members_fn=_get_members,
            )

    # (1) First-run built-in floor: 2099 SSE fails roster_truncated; 2100/2700 passes -> anchors 2164/2783!
    with pytest.raises(IndicatorScanFailed) as e_floor:
        await _run_exchange(day1, 2099, 2700, bse_n=5)
    assert e_floor.value.error_code == "roster_truncated"

    # 2100/2700 passes roster publish (fails source_incomplete on empty klines — roster IS published & anchors written!).
    with pytest.raises(IndicatorScanFailed) as e_d1:
        await _run_exchange(day1, 2100, 2700, bse_n=5)
    assert e_d1.value.error_code == "source_incomplete"
    async with env.analytics_db.analytics_session() as adb:
        a_sse = (await adb.get(AnalyticsMeta, "roster_anchor:cn_stock:SSE")).value  # type: ignore[union-attr]
        a_szse = (await adb.get(AnalyticsMeta, "roster_anchor:cn_stock:SZSE")).value  # type: ignore[union-attr]
        assert a_sse == (2100 * 100) // 97 == 2164
        assert a_szse == (2700 * 100) // 97 == 2783

    # (2) Config seed 2900 on SZSE (and 2200 on SSE) -> ratchet & gradual shrink check (2900 -> 2850 -> 2800 fails).
    with pytest.raises(IndicatorScanFailed) as e_d2:
        await _run_exchange(day2, 2200, 2900, baseline={"cn_stock": {"SSE": 2200, "SZSE": 2900}})
    assert e_d2.value.error_code == "source_incomplete"
    # 2800 < 2900 * 97% (2813) -> roster_truncated!
    with pytest.raises(IndicatorScanFailed) as e_shrink:
        await _run_exchange(day3, 2200, 2800, baseline={"cn_stock": {"SSE": 2200, "SZSE": 2900}})
    assert e_shrink.value.error_code == "roster_truncated"

    # (3) Concurrent overrides (M2): create O1 (2820), then create O2 (2800) -> O1 superseded by O2,
    #     prior_anchor recorded, next run consumes ONLY O2!
    o1 = create_roster_override(
        env.analytics_path,
        scope_key="scope:cn_stock:exchange",
        exchange="SZSE",
        count=2820,
        reason="first estimate",
        by="ops",
        config_baseline_value=2900,
    )
    o2 = create_roster_override(
        env.analytics_path,
        scope_key="scope:cn_stock:exchange",
        exchange="SZSE",
        count=2800,
        reason="confirmed delistings",
        by="ops",
        config_baseline_value=2900,
    )
    async with env.analytics_db.analytics_session() as adb:
        r_o1 = await adb.get(DailyIndicatorRosterOverride, o1.override_id)
        r_o2 = await adb.get(DailyIndicatorRosterOverride, o2.override_id)
        assert r_o1 is not None and r_o1.superseded_by == o2.override_id and r_o1.prior_anchor == 2900
        assert r_o2 is not None and r_o2.superseded_by is None and r_o2.new_anchor == 2800

    # Day 3 run with count=2800 passes & consumes O2 (O1 stays superseded, never consumed).
    with pytest.raises(IndicatorScanFailed) as e_d3:
        await _run_exchange(day3, 2200, 2800, baseline={"cn_stock": {"SSE": 2200, "SZSE": 2900}})
    assert e_d3.value.error_code == "source_incomplete"
    async with env.analytics_db.analytics_session() as adb:
        r_o2_done = await adb.get(DailyIndicatorRosterOverride, o2.override_id)
        assert r_o2_done is not None and r_o2_done.consumed_by_run_id is not None

    # (4) Config baseline non-rebound: unchanged config=2900 does NOT bounce anchor back -> 2800 still passes!
    with pytest.raises(IndicatorScanFailed) as e_d4:
        await _run_exchange(day4, 2200, 2800, baseline={"cn_stock": {"SSE": 2200, "SZSE": 2900}})
    assert e_d4.value.error_code == "source_incomplete"

    # Changing config from 2900 -> 3000 re-seeds once (count 2920 >= 2910 -> anchor 3000);
    # lowering config to 2800 with count 2850 -> anchor max(2800, 2850) = 2850!
    with pytest.raises(IndicatorScanFailed) as e_d5:
        await _run_exchange(day5, 2200, 2920, baseline={"cn_stock": {"SSE": 2200, "SZSE": 3000}})
    assert e_d5.value.error_code == "source_incomplete"
    async with env.analytics_db.analytics_session() as adb:
        assert (await adb.get(AnalyticsMeta, "roster_anchor:cn_stock:SZSE")).value == 3000  # type: ignore[union-attr]

    day5b = date(2026, 4, 27)
    with pytest.raises(IndicatorScanFailed) as e_d5b:
        await _run_exchange(day5b, 2200, 2850, baseline={"cn_stock": {"SSE": 2200, "SZSE": 2800}})
    assert e_d5b.value.error_code == "source_incomplete"
    async with env.analytics_db.analytics_session() as adb:
        assert (await adb.get(AnalyticsMeta, "roster_anchor:cn_stock:SZSE")).value == 2850  # type: ignore[union-attr]

    # (5) M2 CAS race: override created BETWEEN validation and publish_roster ->
    #     failed / roster_state_changed, anchor & override stay at script values!
    day6 = date(2026, 4, 28)
    from app.crud.daily_indicator_queries import roster_anchor

    anc_seen = await roster_anchor("cn_stock", "SZSE", config_baseline=2800, db=env.analytics_db)
    t_d6 = _cn_utc(day6, 15, 43)
    acq6 = await acquire_run(
        day6, "scope:cn_stock:exchange", "cn", t_d6, _cn_utc(date(2026, 4, 29), 0, 0), 3600, db=env.analytics_db
    )
    assert acq6.run_id and acq6.run_token
    m6 = [RosterMember("cn_stock", "000001.SZ", "SZSE")]
    await begin_roster(
        acq6.run_id, acq6.run_token, 1, compute_roster_hash(m6), t_d6, db=env.analytics_db
    )
    await append_roster_batch(acq6.run_id, acq6.run_token, m6, t_d6, db=env.analytics_db)
    # Script creates O3 AFTER validation & BEFORE publish_roster!
    o3 = create_roster_override(
        env.analytics_path,
        scope_key="scope:cn_stock:exchange",
        exchange="SZSE",
        count=2750,
        reason="mid-publish override",
        by="ops",
        config_baseline_value=2800,
    )
    from app.crud.daily_indicator import RosterAnchorCas, RosterStateChangedError

    with pytest.raises(RosterStateChangedError):
        await publish_roster(
            acq6.run_id,
            acq6.run_token,
            t_d6,
            anchor_cas=[
                RosterAnchorCas(
                    domain="cn_stock",
                    exchange="SZSE",
                    count=2920,
                    effective_anchor=anc_seen.effective_anchor,
                    anchor_seen=anc_seen.anchor_seen,
                    config_seen_seen=anc_seen.config_seen_seen,
                    override_id_seen=anc_seen.override_id_seen,
                )
            ],
            db=env.analytics_db,
        )
    async with env.analytics_db.analytics_session() as adb:
        assert (await adb.get(AnalyticsMeta, "roster_anchor:cn_stock:SZSE")).value == 2750  # type: ignore[union-attr]
        r_o3 = await adb.get(DailyIndicatorRosterOverride, o3.override_id)
        assert r_o3 is not None and r_o3.consumed_by_run_id is None

    # (6) Group uuid=NULL -> failed / identity_unavailable; uncatalogued code -> failed / uncatalogued_code!
    user = await env.seed_user_and_instruments([("cn_stock", "600519.SH", "茅台")], username="null_u")
    async with env.primary_sm() as db:
        g_null = Group(user_id=user.id, type="cn_stock", name="NullG", uuid=str(uuid4()))
        db.add(g_null)
        await db.commit()
        g_null_id = g_null.id
        # Manually set uuid=NULL after insert to simulate fail-closed identity corruption.
        await db.execute(text("UPDATE groups SET uuid = NULL WHERE id = :id"), {"id": g_null_id})
        await db.commit()

    async with env.primary_sm() as db:
        with pytest.raises(IndicatorScanFailed) as e_id:
            await run_daily_indicators_scan(
                env.make_ctx(db),
                None,
                group_id=g_null_id,
                now_fn=lambda: _cn_utc(SESSION_T, 15, 50),
                analytics_db=env.analytics_db,
                shared_limiter=env.limiter,
            )
    assert e_id.value.error_code == "identity_unavailable"

    async with env.primary_sm() as db:
        with pytest.raises(IndicatorScanFailed) as e_unc:
            await run_daily_indicators_scan(
                env.make_ctx(db),
                None,
                code="609876.SH",
                now_fn=lambda: _cn_utc(SESSION_T, 15, 50),
                analytics_db=env.analytics_db,
                shared_limiter=env.limiter,
            )
    assert e_unc.value.error_code == "uncatalogued_code"
    _ = bench


async def test_leases_locks_maintenance_concurrent_prune_read_and_misc_invariants(
    env: JobTestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """20s lease ack delay, stale lock holder 0-row renew/release, concurrent read between prune batches, & misc."""
    # (1) Lease ack delay 20s -> local validity = committed lease_until - 15s (t=75, NOT 95).
    t0 = _cn_utc(SESSION_T, 15, 43)
    now_box = [t0]
    guard = RunGuard(t0 + timedelta(seconds=600), wall_clock=lambda: now_box[0])
    now_box[0] = t0 + timedelta(seconds=20)
    assert guard.on_lease_committed(t0 + timedelta(seconds=90)) == t0 + timedelta(seconds=75)

    # (2) Stale lock holder renew/release affects 0 rows; new holder unaffected.
    tok_old = str(uuid4())
    tok_new = str(uuid4())
    assert (await acquire_lock("test_lock", None, tok_old, t0, lease_seconds=60, db=env.analytics_db)).acquired
    t_later = t0 + timedelta(seconds=90)
    assert (await acquire_lock("test_lock", None, tok_new, t_later, lease_seconds=90, db=env.analytics_db)).acquired
    assert await renew_lock("test_lock", None, tok_old, t_later, db=env.analytics_db) is None
    assert await release_lock("test_lock", None, tok_old, t_later, db=env.analytics_db) is False
    async with env.analytics_db.analytics_session() as adb:
        lk = await adb.get(AnalyticsLock, "test_lock")
        assert lk is not None and lk.holder_token == tok_new

    # (3) Concurrent read BETWEEN prune batches (T is latest settled covered date; 600 rows so >=2 batches!):
    #     After batch 1 commits & BEFORE batch 2 (and if budget exhausted / crashed), concurrent
    #     latest_covered_date & fallback NEVER return T, T has 0 settled_covered & 0 day_stats,
    #     and subsequent batches + expire_stale_runs/refresh_settled_covered NEVER recreate them!
    old_t = date(2025, 11, 10)  # Strictly < cutoff for SESSION_T (2026-04-20 - 90d = 2026-01-20)
    win_old = _cn_utc(date(2025, 11, 11), 0, 0)
    t_old = _cn_utc(old_t, 18, 5)
    acq_old = await acquire_run(
        old_t, "scope:cn_stock:exchange", "cn", t_old, win_old, 3600, cutoff=date(2025, 1, 1), db=env.analytics_db
    )
    assert acq_old.run_id and acq_old.run_token
    m_600 = [RosterMember("cn_stock", f"60{i:04d}.SH", "SSE") for i in range(600)]
    await begin_roster(
        acq_old.run_id, acq_old.run_token, 600, compute_roster_hash(m_600), t_old, cutoff=date(2025, 1, 1), db=env.analytics_db
    )
    for off in (0, 500):
        await append_roster_batch(
            acq_old.run_id, acq_old.run_token, m_600[off : off + 500], t_old, cutoff=date(2025, 1, 1), db=env.analytics_db
        )
    await publish_roster(
        acq_old.run_id, acq_old.run_token, t_old, cutoff=date(2025, 1, 1), db=env.analytics_db
    )
    old_rows = [
        ComputedIndicatorRow(**{**_dummy_row(m.code, t_old).__dict__, "session_date": old_t, "last_bar_date": old_t})
        for m in m_600
    ]
    await upsert_indicators(
        acq_old.run_id, acq_old.run_token, old_rows, t_old, cutoff=date(2025, 1, 1), db=env.analytics_db
    )
    await finish_run(
        acq_old.run_id, acq_old.run_token, t_old, cutoff=date(2025, 1, 1), db=env.analytics_db
    )
    assert (await latest_covered_date("cn_stock", db=env.analytics_db)).session_date == old_t

    mid_batch_checked = [False]
    cutoff_now = retention_cutoff(_cn_utc(SESSION_T, 16, 0), retention_days=90)
    assert old_t < cutoff_now

    async def _between_batches(d: date, stage: str, batch_num: int) -> None:
        if d == old_t and batch_num == 1 and not mid_batch_checked[0]:
            mid_batch_checked[0] = True
            # Concurrent read right after batch 1 commits & BEFORE batch 2:
            lcd = await latest_covered_date("cn_stock", db=env.analytics_db)
            assert lcd.session_date != old_t
            async with env.analytics_db.analytics_session() as adb:
                sc_cnt = (
                    await adb.execute(
                        select(func.count()).select_from(DailyIndicatorSettledCovered).where(
                            DailyIndicatorSettledCovered.session_date == old_t
                        )
                    )
                ).scalar_one()
                ds_cnt = (
                    await adb.execute(
                        select(func.count()).select_from(DailyIndicatorDayStats).where(
                            DailyIndicatorDayStats.session_date == old_t
                        )
                    )
                ).scalar_one()
                assert sc_cnt == 0 and ds_cnt == 0
            # refresh_settled_covered on expired T < cutoff must NEVER recreate settled_covered!
            assert await refresh_settled_covered(old_t, "cn_stock", cutoff=cutoff_now, db=env.analytics_db) is False

    pr = await prune_expired(
        cutoff_now,
        budget_s=30.0,
        now=_cn_utc(SESSION_T, 16, 0),
        on_batch_committed=_between_batches,
        db=env.analytics_db,
    )
    assert mid_batch_checked[0] is True
    assert old_t in pr.dates_pruned and pr.deleted_indicators == 600

    # (4) Misc invariants: JobRun.error sanitized (no paths/tokens), email_to rejected,
    #     payload is None, ctx.kline untouched, _UNWARMED_JOBS, ctx.job_id persisted!
    assert JOB_NAME in _UNWARMED_JOBS
    assert env.kline.calls == 0
    with pytest.raises(ValueError, match="邮件"):
        validate(code=None, frequency="1d", scope_type="cn_stock", email_to=["x@y.com"])

    monkeypatch.setattr("app.services.scheduler.runner.async_session", env.primary_sm)
    monkeypatch.setattr("app.core.analytics_db._default_db", env.analytics_db)
    async with env.primary_sm() as db:
        err_job = ScheduledJob(
            name="sanitized-err",
            job_name=JOB_NAME,
            code="609111.SH",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"times": ["15:43"]},
            params={"scope_type": "cn_stock"},
            channels=[],
            enabled=True,
        )
        db.add(err_job)
        await db.commit()
        await db.refresh(err_job)

    from app.services.scheduler.registry import job_registry

    async def _failing_scan(ctx: JobContext, state: Any, **kw: Any) -> dict[str, Any]:
        # Simulate unexpected error containing a sensitive path & bearer token!
        def _boom(**_kw: Any) -> Any:
            raise RuntimeError("boom /etc/secret/path?api_key=sk_live_1234567890abcdef")

        return await run_daily_indicators_scan(
            ctx,
            state,
            code=kw.get("code"),
            scope_type=kw.get("scope_type"),
            now_fn=lambda: _cn_utc(SESSION_T, 15, 50),
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
            provider_factory=_boom,
        )

    monkeypatch.setitem(
        job_registry._jobs,
        JOB_NAME,
        dataclasses.replace(job_registry.get(JOB_NAME), fn=_failing_scan),
    )
    rt = JobRuntime(kline=env.kline, settings=env.settings)
    await run_job(err_job.id, rt)
    async with env.primary_sm() as db:
        jr = (
            await db.execute(select(JobRun).where(JobRun.job_id == err_job.id).limit(1))
        ).scalar_one()
        assert jr.status == "error"
        assert jr.error is not None
        assert "IndicatorScanFailed: daily_indicators_scan failed: internal (run " in jr.error
        assert "/etc/secret" not in jr.error
        assert "sk_live_" not in jr.error
    async with env.analytics_db.analytics_session() as adb:
        run_r = (
            await adb.execute(
                select(DailyIndicatorRun).where(
                    DailyIndicatorRun.session_date == SESSION_T,
                    DailyIndicatorRun.scope_key == "code:cn_stock:609111.SH",
                )
            )
        ).scalar_one()
        assert run_r.job_id == err_job.id and run_r.error_code == "internal"


# ==================================== 6. T-133 fixes & full 5.6 coverage


async def test_atomic_group_snapshot_begin_isolates_concurrent_group_recreate(
    env: JobTestEnv,
) -> None:
    """T-133 MEDIUM #3: explicit SQLite BEGIN prevents concurrent group delete+recreate from mixing members."""
    from sqlalchemy import event

    from app.models.instrument import InstrumentGroupLink
    from app.services.scheduler.jobs.daily_indicators_scan import resolve_scope

    user = await env.seed_user_and_instruments(
        [("cn_stock", "600519.SH", "茅台"), ("cn_stock", "000001.SZ", "平安")],
        username="snap_u",
    )
    uuid_1 = str(uuid4())
    uuid_2 = str(uuid4())
    async with env.primary_sm() as db:
        inst_1 = (
            await db.execute(select(Instrument).where(Instrument.code == "600519.SH"))
        ).scalar_one()
        inst_2 = (
            await db.execute(select(Instrument).where(Instrument.code == "000001.SZ"))
        ).scalar_one()
        g = Group(user_id=user.id, type="cn_stock", name="AtomicG", uuid=uuid_1)
        db.add(g)
        await db.flush()
        gid = g.id
        db.add(InstrumentGroupLink(group_id=gid, instrument_id=inst_1.id))
        await db.commit()
        inst_2_id = inst_2.id

    seen_sql: list[str] = []
    mutated_once = [False]

    def _after_cursor_execute(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        seen_sql.append(statement.strip())
        # Right after the Group+User SELECT (BEFORE the members SELECT!), concurrently
        # delete & recreate group id=gid with uuid_2 and member 000001.SZ!
        if "FROM groups" in statement and not mutated_once[0]:
            mutated_once[0] = True
            w = sqlite3.connect(env.primary_path)
            w.execute("DELETE FROM instrument_group_links WHERE group_id = ?", (gid,))
            w.execute("DELETE FROM groups WHERE id = ?", (gid,))
            w.execute(
                "INSERT INTO groups (id, user_id, type, name, uuid) VALUES (?, ?, 'cn_stock', 'AtomicG', ?)",
                (gid, user.id, uuid_2),
            )
            w.execute(
                "INSERT INTO instrument_group_links (group_id, instrument_id) VALUES (?, ?)",
                (gid, inst_2_id),
            )
            w.commit()
            w.close()

    event.listen(env.primary_engine.sync_engine, "after_cursor_execute", _after_cursor_execute)
    try:
        async with env.primary_sm() as db:
            norm = validate(group_id=gid, frequency="1d")
            res1 = await resolve_scope(env.make_ctx(db), norm)
    finally:
        event.remove(env.primary_engine.sync_engine, "after_cursor_execute", _after_cursor_execute)

    assert mutated_once[0] is True
    assert any(s.upper() == "BEGIN" for s in seen_sql)
    # Must read uuid_1 WITH uuid_1's own member 600519.SH (NEVER mixed with 000001.SZ!).
    assert res1.scope_key == f"group:{uuid_1}"
    assert [m.code for m in res1.members] == ["600519.SH"]

    # Recycled group_id: subsequent read resolves brand-new scope_key group:{uuid_2} with 000001.SZ!
    async with env.primary_sm() as db:
        norm = validate(group_id=gid, frequency="1d")
        res2 = await resolve_scope(env.make_ctx(db), norm)
    assert res2.scope_key == f"group:{uuid_2}"
    assert [m.code for m in res2.members] == ["000001.SZ"]


async def test_non_lease_heartbeat_error_cancels_guard_and_writes_fenced_cancelled_terminal(
    env: JobTestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-133 LOW #5: transient non-lease heartbeat error cancels RunGuard but still writes fenced terminal."""
    from app.crud.daily_indicator import DbBusyError
    from app.services.scheduler.jobs import daily_indicators_scan as scan_mod

    await env.seed_user_and_instruments([("cn_stock", "600519.SH", "茅台")])
    bench = _bench_frames(SESSION_T)
    stock_df = _make_bars(SESSION_T, base_close=100.0)
    clock = VirtualClock(_cn_utc(SESSION_T, 15, 43))

    hb_calls = [0]
    real_hb = scan_mod.heartbeat

    async def _flaky_hb(*args: Any, **kwargs: Any) -> datetime:
        hb_calls[0] += 1
        if hb_calls[0] >= 3:
            # Transient DB busy error during Round 1 reconcile wait (DB lease is STILL valid!).
            raise DbBusyError("transient_hb_busy")
        return await real_hb(*args, **kwargs)

    monkeypatch.setattr(scan_mod, "heartbeat", _flaky_hb)

    async with env.primary_sm() as db:
        res = await run_daily_indicators_scan(
            env.make_ctx(db),
            None,
            code="600519.SH",
            scope_type="cn_stock",
            retry_rounds=1,
            retry_interval_s=600,
            run_timeout_s=1800,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
            provider_factory=lambda **kw: FakeScanProvider(
                lambda codes: {c: bench.get(c, stock_df) for c in codes},
                **kw,
            ),
        )
    # Round 0 wrote provisional row; transient hb error cancelled Round 1 wait while lease stayed valid ->
    # owner wrote fenced `unreconciled / cancelled` (NOT `lost_lease` / `interrupted`)!
    assert res["state"]["status"] == "unreconciled"
    assert res["state"]["error_code"] == "cancelled"
    async with env.analytics_db.analytics_session() as adb:
        run_row = (
            await adb.execute(
                select(DailyIndicatorRun).where(
                    DailyIndicatorRun.session_date == SESSION_T,
                    DailyIndicatorRun.scope_key == "code:cn_stock:600519.SH",
                )
            )
        ).scalar_one()
        assert run_row.status == "unreconciled" and run_row.error_code == "cancelled"


async def test_startup_maintenance_degrades_on_db_busy_and_calendar_unavailable_writes_ledger(
    env: JobTestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-133 LOW #6 & #7: startup_maintenance degrades on DbBusyError; calendar_unavailable records ledger."""
    from app.crud.daily_indicator import DbBusyError
    from app.scheduler import analytics_maintenance as maint_mod

    # (1) startup_maintenance degrades gracefully on DbBusyError instead of aborting scheduler startup.
    async def _busy_expire(*args: Any, **kwargs: Any) -> list[int]:
        raise DbBusyError("transient_startup_busy")

    monkeypatch.setattr(maint_mod, "expire_stale_runs", _busy_expire)
    out = await maint_mod.startup_maintenance(
        now=_cn_utc(SESSION_T, 15, 43), analytics_db=env.analytics_db
    )
    assert out == []
    monkeypatch.undo()

    # (2) CalendarUnavailableError records `failed / calendar_unavailable` ledger row (0 HTTP).
    far_future = _cn_utc(date(2035, 6, 4), 16, 0)
    async with env.primary_sm() as db:
        with pytest.raises(IndicatorScanFailed) as exc_cal:
            await run_daily_indicators_scan(
                env.make_ctx(db),
                None,
                scope_type="cn_stock",
                now_fn=lambda: far_future,
                analytics_db=env.analytics_db,
                shared_limiter=env.limiter,
            )
    assert exc_cal.value.error_code == "calendar_unavailable"
    assert exc_cal.value.run_id is not None
    async with env.analytics_db.analytics_session() as adb:
        cal_row = await adb.get(DailyIndicatorRun, exc_cal.value.run_id)
        assert cal_row is not None
        assert cal_row.status == "failed" and cal_row.error_code == "calendar_unavailable"

    # (3) Analytics DB unavailable reports analytics_unavailable (distinct from db_busy).
    unavail_db = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{env.tmp_path / 'missing_adb.db'}"
    )
    async with env.primary_sm() as db:
        with pytest.raises(IndicatorScanFailed) as exc_unavail:
            await run_daily_indicators_scan(
                env.make_ctx(db),
                None,
                scope_type="cn_stock",
                now_fn=lambda: _cn_utc(SESSION_T, 15, 50),
                analytics_db=unavail_db,
                shared_limiter=env.limiter,
            )
    assert exc_unavail.value.error_code == "analytics_unavailable"


async def test_task56_building_crash_concurrent_overrides_writes_and_maintenance_boundaries(
    env: JobTestEnv,
) -> None:
    """Explicit 5.6 coverage: mid-building crash takeover, concurrent overrides, 4-tier writes, SQLITE_FULL, date_type_cap & prune boundaries."""
    import threading

    from app.crud.daily_indicator import (
        DateTypeCapExceededError,
        DiskFullError,
        ExpiredSessionError,
        RunDeadlineExceededError,
    )

    t0 = _cn_utc(SESSION_T, 15, 43)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    # (1) Crash mid-building roster -> takeover discards building members & rebuilds clean ready roster!
    await env.seed_user_and_instruments([("cn_stock", "600519.SH", "茅台")])
    acq_crash = await acquire_run(
        SESSION_T, "code:cn_stock:600519.SH", "cn", t0, win_end, 3600, db=env.analytics_db
    )
    assert acq_crash.run_id and acq_crash.run_token
    stale_m = RosterMember("cn_stock", "609999.SH", "SSE")
    await begin_roster(
        acq_crash.run_id,
        acq_crash.run_token,
        2,
        compute_roster_hash([stale_m]),
        t0,
        db=env.analytics_db,
    )
    await append_roster_batch(
        acq_crash.run_id, acq_crash.run_token, [stale_m], t0, db=env.analytics_db
    )
    # Crashes before publish_roster -> lease expires -> takeover rebuilds clean ready roster!
    clock_tk = VirtualClock(t0 + timedelta(minutes=3))
    bench = _bench_frames(SESSION_T)
    stock_df = _make_bars(SESSION_T, base_close=100.0)
    async with env.primary_sm() as db:
        tk_res = await run_daily_indicators_scan(
            env.make_ctx(db),
            None,
            code="600519.SH",
            scope_type="cn_stock",
            retry_rounds=1,
            now_fn=clock_tk.now,
            sleep_fn=clock_tk.sleep,
            analytics_db=env.analytics_db,
            shared_limiter=env.limiter,
            provider_factory=lambda **kw: FakeScanProvider(
                lambda codes: {c: bench.get(c, stock_df) for c in codes},
                **kw,
            ),
        )
    assert tk_res["state"]["status"] == "complete" and tk_res["state"]["expected"] == 1

    # (2) Concurrent script overrides serialized by BEGIN IMMEDIATE + partial unique index.
    ov_results: list[int] = []
    ov_errors: list[BaseException] = []

    def _run_ov(cnt: int) -> None:
        try:
            r = create_roster_override(
                env.analytics_path,
                scope_key="scope:cn_stock:exchange",
                exchange="SSE",
                count=cnt,
                reason=f"concurrent-{cnt}",
                by="ops",
            )
            ov_results.append(r.override_id)
        except BaseException as exc:  # noqa: BLE001
            ov_errors.append(exc)

    th1 = threading.Thread(target=_run_ov, args=(2150,))
    th2 = threading.Thread(target=_run_ov, args=(2160,))
    th1.start()
    th2.start()
    th1.join(timeout=5.0)
    th2.join(timeout=5.0)
    assert ov_errors == [] and len(ov_results) == 2
    async with env.analytics_db.analytics_session() as adb:
        pending_ovs = (
            await adb.execute(
                select(DailyIndicatorRosterOverride).where(
                    DailyIndicatorRosterOverride.domain == "cn_stock",
                    DailyIndicatorRosterOverride.exchange == "SSE",
                    DailyIndicatorRosterOverride.consumed_by_run_id.is_(None),
                    DailyIndicatorRosterOverride.superseded_by.is_(None),
                )
            )
        ).scalars().all()
        assert len(pending_ovs) == 1

    # (3) Writes: <=47 rows/stmt (100 rows -> >=3 statements), 4-tier/6-rule protection,
    #     publish_roster past deadline rejected, >12,000 -> date_type_cap, & real SQLITE_FULL!
    acq_w = await acquire_run(
        SESSION_T, "codes:write_checks", "cn", t0, win_end, 1800, db=env.analytics_db
    )
    assert acq_w.run_id and acq_w.run_token
    rows_100 = [_dummy_row(f"60{i:04d}.SH", t0) for i in range(100)]
    up_100 = await upsert_indicators(
        acq_w.run_id, acq_w.run_token, rows_100, t0, db=env.analytics_db
    )
    assert up_100.written == 100 and up_100.statements >= 3  # ceil(100/47) == 3

    # Identical replay writes 0 rows; unconfirmed reread never overwrites reconciled; force_refresh preserves non-gapped!
    t_rec = t0 + timedelta(minutes=12)
    acq_w2 = await acquire_run(
        SESSION_T, "codes:write_checks", "cn", t_rec, win_end, 60, db=env.analytics_db
    )
    assert acq_w2.run_id and acq_w2.run_token
    rows_rec0 = ComputedIndicatorRow(**{**rows_100[0].__dict__, "read_at": t_rec.replace(tzinfo=UTC)})
    await upsert_indicators(
        acq_w2.run_id, acq_w2.run_token, [rows_rec0], t_rec, db=env.analytics_db
    )
    # Reconciled row at 15:55: unconfirmed different-fp reread at +30s (within lease) must NOT overwrite close=10.0!
    unconfirmed = ComputedIndicatorRow(
        **{
            **rows_100[0].__dict__,
            "bar_fp": "different_fp_000",
            "close": 99.0,
            "read_at": (t_rec + timedelta(seconds=30)).replace(tzinfo=UTC),
        }
    )
    up_noop = await upsert_indicators(
        acq_w2.run_id, acq_w2.run_token, [unconfirmed], t_rec + timedelta(seconds=30), db=env.analytics_db
    )
    assert up_noop.written == 0
    # force_refresh with gapped=True must NOT overwrite stored gapped=False!
    gapped_fr = ComputedIndicatorRow(
        **{
            **rows_100[0].__dict__,
            "gapped": True,
            "close": 88.0,
            "read_at": (t_rec + timedelta(seconds=40)).replace(tzinfo=UTC),
        }
    )
    await upsert_indicators(
        acq_w2.run_id,
        acq_w2.run_token,
        [gapped_fr],
        t_rec + timedelta(seconds=40),
        force_refresh=True,
        db=env.analytics_db,
    )
    async with env.analytics_db.analytics_session() as adb:
        kept = (
            await adb.execute(
                select(DailyIndicator).where(
                    DailyIndicator.session_date == SESSION_T, DailyIndicator.code == "600000.SH"
                )
            )
        ).scalar_one()
        assert kept.gapped is False

    # publish_roster past run_deadline_at (60s) while lease_until (90s) is still valid -> rejected!
    assert acq_w2.run_deadline_at is not None
    await begin_roster(
        acq_w2.run_id, acq_w2.run_token, 1, compute_roster_hash([stale_m]), t_rec, db=env.analytics_db
    )
    await append_roster_batch(
        acq_w2.run_id, acq_w2.run_token, [stale_m], t_rec, db=env.analytics_db
    )
    with pytest.raises(RunDeadlineExceededError):
        await publish_roster(
            acq_w2.run_id,
            acq_w2.run_token,
            acq_w2.run_deadline_at + timedelta(seconds=1),
            db=env.analytics_db,
        )

    # >12,000 rows per (T, type) -> DateTypeCapExceededError!
    acq_cap = await acquire_run(
        SESSION_T, "codes:cap_check", "cn", t_rec, win_end, 1800, db=env.analytics_db
    )
    assert acq_cap.run_id and acq_cap.run_token
    with pytest.raises(DateTypeCapExceededError):
        await upsert_indicators(
            acq_cap.run_id,
            acq_cap.run_token,
            [_dummy_row(f"68{i:04d}.SH", t_rec) for i in range(12_005)],
            t_rec,
            db=env.analytics_db,
        )

    # Real SQLITE_FULL via PRAGMA max_page_count on a dedicated tiny analytics DB!
    tiny_adb = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{env.tmp_path / 'tiny_full.db'}",
        primary_url=f"sqlite+aiosqlite:///{env.primary_path}",
        rate_limit_db_path=str(env.rl_path),
    )
    assert await tiny_adb.init_analytics_db() is True
    try:
        acq_f = await acquire_run(
            SESSION_T, "codes:full_test", "cn", t0, win_end, 1800, db=tiny_adb
        )
        assert acq_f.run_id and acq_f.run_token
        async with tiny_adb.analytics_session() as sess:
            await sess.execute(text("PRAGMA max_page_count = 1"))
            with pytest.raises(DiskFullError):
                await upsert_indicators(
                    acq_f.run_id,
                    acq_f.run_token,
                    [_dummy_row(f"60{i:04d}.SH", t0) for i in range(200)],
                    t0,
                    session=sess,
                )
    finally:
        await tiny_adb.dispose_analytics_engine()

    # (4) Maintenance boundaries: 90-day cutoff retention (cutoff retained, cutoff-1d deleted),
    #     active lease skips expired date, and prod path rejects expired T < cutoff!
    cutoff_d = retention_cutoff(_cn_utc(SESSION_T, 16, 0), retention_days=90)
    day_keep = cutoff_d
    day_drop = cutoff_d - timedelta(days=1)
    day_active = cutoff_d - timedelta(days=2)

    for d_val, keep_active in ((day_keep, False), (day_drop, False), (day_active, True)):
        t_d = _cn_utc(d_val, 16, 0)
        w_d = t_d + timedelta(hours=4)
        acq_m = await acquire_run(
            d_val,
            f"codes:maint_{d_val.isoformat()}",
            "cn",
            t_d,
            w_d,
            3600,
            cutoff=date(2025, 1, 1),
            db=env.analytics_db,
        )
        assert acq_m.run_id and acq_m.run_token
        if keep_active:
            async with env.analytics_db.analytics_session() as adb:
                await adb.execute(
                    update(DailyIndicatorRun)
                    .where(DailyIndicatorRun.run_id == acq_m.run_id)
                    .values(lease_until=_cn_utc(SESSION_T, 16, 5))
                )
                await adb.commit()
        else:
            await finish_run(
                acq_m.run_id, acq_m.run_token, t_d, cutoff=date(2025, 1, 1), db=env.analytics_db
            )

    # Prod path rejects expired T < cutoff!
    with pytest.raises(ExpiredSessionError):
        await upsert_indicators(
            acq_cap.run_id,
            acq_cap.run_token,
            [_dummy_row("609998.SH", t_rec)],
            t_rec,
            cutoff=SESSION_T + timedelta(days=1),
            db=env.analytics_db,
        )

    pr_b = await prune_expired(
        cutoff_d, budget_s=30.0, now=_cn_utc(SESSION_T, 16, 0), db=env.analytics_db
    )
    assert day_drop in pr_b.dates_pruned
    assert day_keep not in pr_b.dates_pruned
    assert day_active in pr_b.dates_skipped_active_lease


# ======================================= 7. T-136 HIGH & MEDIUM regression tests


async def test_heartbeat_lock_handoff_keeps_run_and_lock_leases_identical(
    env: JobTestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-136 HIGH #1: delayed acquire_lock ack + concurrent heartbeat never diverge run & lock lease_until."""
    from app.services.scheduler.jobs import daily_indicators_scan as scan_mod

    t0 = _cn_utc(SESSION_T, 15, 43)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    acq = await acquire_run(
        SESSION_T, "codes:handoff_probe", "cn", t0, win_end, 3600, db=env.analytics_db
    )
    assert acq.run_id and acq.run_token and acq.run_deadline_at and acq.lease_until

    # (1) Real SQLite delayed-ack probe: acquire_lock commits in SQLite and then pauses before
    #     returning while a concurrent _do_heartbeat_once task runs at t0 + 30s!
    now_box = [t0]
    guard = RunGuard(acq.run_deadline_at, lease_until=acq.lease_until, wall_clock=lambda: now_box[0])
    hb_state = scan_mod._HeartbeatState()
    lock_committed = asyncio.Event()
    release_ack = asyncio.Event()
    real_acquire_lock = scan_mod.acquire_lock

    async def _delayed_ack_acquire(*args: Any, **kwargs: Any) -> Any:
        res = await real_acquire_lock(*args, **kwargs)
        lock_committed.set()
        await release_ack.wait()
        return res

    monkeypatch.setattr(scan_mod, "acquire_lock", _delayed_ack_acquire)

    acq_task = asyncio.create_task(
        scan_mod._acquire_scan_lock_with_wait(
            acq.run_id,
            acq.run_token,
            guard,
            hb_state,
            now_fn=lambda: now_box[0],
            analytics_db=env.analytics_db,
        )
    )
    await lock_committed.wait()
    # Advance 30s and launch a competing heartbeat tick BEFORE acquire_lock returns!
    now_box[0] = t0 + timedelta(seconds=30)
    hb_task = asyncio.create_task(
        scan_mod._do_heartbeat_once(
            acq.run_id,
            acq.run_token,
            guard,
            hb_state,
            now_fn=lambda: now_box[0],
            analytics_db=env.analytics_db,
        )
    )
    await asyncio.sleep(0.02)
    release_ack.set()
    got_lock, hb_ok = await asyncio.gather(acq_task, hb_task)
    assert got_lock is True and hb_ok is True and hb_state.holding_lock is True

    async with env.analytics_db.analytics_session() as adb:
        run_row = await adb.get(DailyIndicatorRun, acq.run_id)
        lk_row = await adb.get(AnalyticsLock, SCAN_LOCK_NAME)
        assert run_row is not None and lk_row is not None
        assert run_row.lease_until == lk_row.lease_until
        assert run_row.lease_until >= t0 + timedelta(seconds=120)

    # (2) DB defense-in-depth: even a direct heartbeat(..., holding_lock=False) keeps lock in lockstep!
    t_60 = t0 + timedelta(seconds=60)
    committed = await heartbeat(
        acq.run_id, acq.run_token, t_60, holding_lock=False, db=env.analytics_db
    )
    async with env.analytics_db.analytics_session() as adb:
        run_row2 = await adb.get(DailyIndicatorRun, acq.run_id)
        lk_row2 = await adb.get(AnalyticsLock, SCAN_LOCK_NAME)
        assert run_row2 is not None and lk_row2 is not None
        assert run_row2.lease_until == lk_row2.lease_until == committed
        assert run_row2.lease_until >= t_60 + timedelta(seconds=90)


async def test_sweeper_atomic_recheck_never_retires_intent_when_owner_acquires_live_lease(
    env: JobTestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-136 HIGH #2: concurrent acquire_run committing before sweeper transition keeps intent pending."""
    from app.scheduler import analytics_maintenance as maint_mod

    t0 = _cn_utc(SESSION_T, 15, 50)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    async with env.primary_sm() as db:
        job = ScheduledJob(
            name="sweeper-race-job",
            job_name=JOB_NAME,
            code="600519.SH",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"time": "15:43"},
            params={"scope_type": "cn_stock"},
            channels=[],
            enabled=True,
        )
        db.add(job)
        await db.commit()
        await db.refresh(job)
    fp = job_fingerprint(job)
    assert fp is not None

    # Seed a `complete` ledger row (would be `not_eligible`!) + a `pending` reconcile intent.
    acq0 = await acquire_run(
        SESSION_T,
        "code:cn_stock:600519.SH",
        "cn",
        t0,
        win_end,
        3600,
        job_id=job.id,
        job_fingerprint=fp,
        db=env.analytics_db,
    )
    assert acq0.run_id and acq0.run_token
    m = RosterMember("cn_stock", "600519.SH", "SSE")
    await begin_roster(
        acq0.run_id, acq0.run_token, 1, compute_roster_hash([m]), t0, db=env.analytics_db
    )
    await append_roster_batch(acq0.run_id, acq0.run_token, [m], t0, db=env.analytics_db)
    await publish_roster(acq0.run_id, acq0.run_token, t0, db=env.analytics_db)
    await upsert_indicators(
        acq0.run_id, acq0.run_token, [_dummy_row("600519.SH", t0)], t0, db=env.analytics_db
    )
    await upsert_indicators(
        acq0.run_id,
        acq0.run_token,
        [_dummy_row("600519.SH", t0 + timedelta(minutes=12))],
        t0 + timedelta(seconds=10),
        db=env.analytics_db,
    )
    term0 = await finish_run(acq0.run_id, acq0.run_token, t0 + timedelta(seconds=15), db=env.analytics_db)
    assert term0.status == "complete"

    t_sw = t0 + timedelta(seconds=20)
    intent = await create_intent(
        acq0.run_id, SESSION_T, "code:cn_stock:600519.SH", "reconcile", job.id, fp, t_sw, db=env.analytics_db
    )
    assert intent is not None

    # Intercept right before sweeper's atomic transition: a concurrent manual owner acquires a
    # LIVE running lease on `(T, scope_key)`!
    real_eval = maint_mod.evaluate_and_transition_pending_intent
    raced = [False]

    async def _race_acquire_then_eval(*args: Any, **kwargs: Any) -> Any:
        if not raced[0]:
            raced[0] = True
            man_acq = await acquire_run(
                SESSION_T,
                "code:cn_stock:600519.SH",
                "cn",
                t_sw,
                win_end,
                3600,
                job_id=job.id,
                job_fingerprint=fp,
                db=env.analytics_db,
            )
            assert man_acq.outcome == "acquired"
        return await real_eval(*args, **kwargs)

    monkeypatch.setattr(maint_mod, "evaluate_and_transition_pending_intent", _race_acquire_then_eval)

    dispatched: list[Any] = []

    class _Mgr:
        def run_now(self, j: ScheduledJob, origin: Any = None) -> bool:
            dispatched.append(origin)
            return True

    sw = RetrySweeper(_Mgr(), primary_session_factory=env.primary_sm, analytics_db=env.analytics_db)
    res = await sw.run_once(now=t_sw)
    assert raced[0] is True
    assert res.deferred_busy == 1 and res.retired == 0 and dispatched == []

    async with env.analytics_db.analytics_session() as adb:
        i_row = await adb.get(DailyIndicatorRetryIntent, intent.intent_id)
        r_row = await adb.get(DailyIndicatorRun, acq0.run_id)
        assert i_row is not None and i_row.state == "pending"
        assert r_row is not None and r_row.status == "running"


async def test_prune_rechecks_wal_post_prune_and_bounds_checkpoint_under_pinned_reader(
    env: JobTestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-136 MEDIUM #4: prune re-checks WAL post-prune and bounds TRUNCATE under a pinned WAL reader."""
    import time as time_mod

    from app.scheduler import analytics_maintenance as maint_mod

    # Seed an expired date so prune_expired writes WAL frames during pruning.
    old_t = date(2025, 11, 10)
    t_old = _cn_utc(old_t, 16, 0)
    acq = await acquire_run(
        old_t,
        "codes:wal_prune",
        "cn",
        t_old,
        t_old + timedelta(hours=4),
        3600,
        cutoff=date(2025, 1, 1),
        db=env.analytics_db,
    )
    assert acq.run_id and acq.run_token
    await finish_run(acq.run_id, acq.run_token, t_old, cutoff=date(2025, 1, 1), db=env.analytics_db)

    # Lower WAL high-water threshold to 1 byte so any post-prune WAL triggers checkpoint logic.
    monkeypatch.setattr(maint_mod, "WAL_HIGH_WATER_BYTES", 1)

    # Pin the WAL with an active SQLite reader transaction!
    reader = sqlite3.connect(env.analytics_path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM daily_indicator_runs").fetchone()

    try:
        # (1) Short budget (0.05s <= 1.0s): checkpoint MUST be skipped immediately (never stretch to 450ms!).
        ckpt_calls = [0]
        orig_ckpt = env.analytics_db.checkpoint_truncate_if_idle

        async def _spy_ckpt(*args: Any, **kwargs: Any) -> tuple[int, int, int] | None:
            ckpt_calls[0] += 1
            return await orig_ckpt(*args, **kwargs)

        monkeypatch.setattr(env.analytics_db, "checkpoint_truncate_if_idle", _spy_ckpt)

        t0 = time_mod.monotonic()
        await maint_mod.run_prune_once(
            now=_cn_utc(SESSION_T, 16, 0),
            budget_s=0.05,
            analytics_db=env.analytics_db,
        )
        short_elapsed = time_mod.monotonic() - t0
        assert ckpt_calls[0] == 0
        assert short_elapsed < 0.25

        # (2) Budget > 1.0s (1.25s) with pinned reader and NO active run lease:
        #     checkpoint runs with deadline-bounded slices and completes cleanly near ~1.25s (NEVER 30s!).
        t1 = time_mod.monotonic()
        await maint_mod.run_prune_once(
            now=_cn_utc(SESSION_T, 16, 0),
            budget_s=1.25,
            analytics_db=env.analytics_db,
        )
        bounded_elapsed = time_mod.monotonic() - t1
        assert ckpt_calls[0] == 1
        assert bounded_elapsed < 2.2

        # (3) T-138 MEDIUM #4: concurrent acquire_run committing right after prune_expired /
        #     post-prune health check (and right before checkpoint_truncate_if_idle) MUST prevent
        #     TRUNCATE from running under a live lease (aborts in << 1s, returns None)!
        t_live = _cn_utc(SESSION_T, 16, 0)
        win_live = _cn_utc(date(2026, 4, 21), 0, 0)
        ckpt_results: list[tuple[int, int, int] | None] = []

        async def _acquire_then_ckpt(*args: Any, **kwargs: Any) -> tuple[int, int, int] | None:
            # Real acquire_run commits a live run lease RIGHT BEFORE checkpoint_truncate_if_idle!
            live_acq = await acquire_run(
                SESSION_T, "codes:ckpt_fence_pre", "cn", t_live, win_live, 3600, db=env.analytics_db
            )
            assert live_acq.outcome == "acquired"
            res = await orig_ckpt(*args, **kwargs)
            ckpt_results.append(res)
            return res

        monkeypatch.setattr(env.analytics_db, "checkpoint_truncate_if_idle", _acquire_then_ckpt)
        t2 = time_mod.monotonic()
        await maint_mod.run_prune_once(
            now=t_live,
            budget_s=1.5,
            analytics_db=env.analytics_db,
        )
        pre_race_elapsed = time_mod.monotonic() - t2
        assert ckpt_results == [None]
        assert pre_race_elapsed < 0.35

        # Expire the live lease from (3) so (4) starts genuinely idle, then launch a concurrent
        # acquire_run at +60ms WHILE checkpoint_truncate_if_idle is waiting on the pinned WAL reader:
        # acquire_run commits promptly and TRUNCATE aborts well before the 1.5s budget!
        await expire_stale_runs(t_live + timedelta(minutes=5), db=env.analytics_db)
        monkeypatch.setattr(env.analytics_db, "checkpoint_truncate_if_idle", orig_ckpt)
        t_mid = t_live + timedelta(minutes=6)
        mid_acq_done: list[str] = []

        async def _concurrent_acquire() -> None:
            await asyncio.sleep(0.06)
            r_mid = await acquire_run(
                SESSION_T, "codes:ckpt_fence_mid", "cn", t_mid, win_live, 3600, db=env.analytics_db
            )
            mid_acq_done.append(r_mid.outcome)

        t3 = time_mod.monotonic()
        acq_task = asyncio.create_task(_concurrent_acquire())
        mid_res = await env.analytics_db.checkpoint_truncate_if_idle(t_mid, budget_s=1.5)
        await acq_task
        mid_elapsed = time_mod.monotonic() - t3
        assert mid_acq_done == ["acquired"]
        assert mid_res is None
        assert mid_elapsed < 0.5
    finally:
        reader.execute("ROLLBACK")
        reader.close()


async def test_checkpoint_trace_hook_acquire_run_serializes_without_truncating_under_live_lease(
    env: JobTestEnv,
) -> None:
    """T-141 MEDIUM #4: ckpt.lock serializes acquire_run fired in PRAGMA wal_checkpoint trace."""
    import threading
    import time as time_mod

    from sqlalchemy import event

    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    async def _grow_wal(prefix: str) -> int:
        # Write enough frames to ensure a non-trivial >32 KiB WAL.
        async with env.analytics_db.analytics_session() as sess:
            for i in range(60):
                sess.add(AnalyticsMeta(key=f"{prefix}:{i}", value=i))
            await sess.commit()
        wal_p = Path(f"{env.analytics_path}-wal")
        return wal_p.stat().st_size if wal_p.exists() else 0

    # --- Part A: Unpinned WAL — trace callback fires acquire_run right at PRAGMA wal_checkpoint(TRUNCATE).
    #     ckpt.lock holds until OP_Checkpoint finishes, so acquire_run CANNOT commit before OP_Checkpoint
    #     (zero truncation under a live lease), and both operations complete cleanly.
    wal_a0 = await _grow_wal("trace_a")
    assert wal_a0 > 0

    events_a: list[str] = []
    acq_outcome_a: list[str] = []
    acq_thread_a: list[threading.Thread] = []

    def _run_acquire_bg(
        scope: str, acq_now: datetime, out_list: list[str], ev_list: list[str]
    ) -> None:
        async def _go() -> None:
            worker_adb = AnalyticsDatabase(
                analytics_url=f"sqlite+aiosqlite:///{env.analytics_path}",
                primary_url=f"sqlite+aiosqlite:///{env.primary_path}",
                rate_limit_db_path=str(env.rl_path),
            )
            assert await worker_adb.init_analytics_db() is True
            try:
                res = await acquire_run(
                    SESSION_T, scope, "cn", acq_now, win_end, 3600, db=worker_adb
                )
                ev_list.append("acquire_committed")
                out_list.append(res.outcome)
            finally:
                await worker_adb.dispose_analytics_engine()

        asyncio.run(_go())

    trace_fired_a = [False]

    def _attach_trace_a(dbapi_conn: Any, _rec: Any, _proxy: Any) -> None:
        raw_aio = getattr(dbapi_conn, "_connection", None)
        native = getattr(raw_aio, "_conn", None) if raw_aio is not None else None
        if native is None:
            return

        def _on_sql(sql: str) -> None:
            if "wal_checkpoint(TRUNCATE)" in sql and not trace_fired_a[0]:
                trace_fired_a[0] = True
                events_a.append("checkpoint_trace_entered")
                th = threading.Thread(
                    target=_run_acquire_bg,
                    args=("codes:trace_a_owner", t_now, acq_outcome_a, events_a),
                )
                acq_thread_a.append(th)
                th.start()
                # Give acquire_run thread time to reach ckpt.lock and prove it is blocked!
                time_mod.sleep(0.03)

        native.set_trace_callback(_on_sql)

    assert env.analytics_db.engine is not None
    # Install trace on every existing & newly checked-out pooled connection.
    event.listen(env.analytics_db.engine.sync_engine, "checkout", _attach_trace_a)
    try:
        # Part A injects a synchronous 30ms sleep + thread spawn inside the SQL
        # trace callback; use slice_ms=500 so Slice 1 doesn't expire its default
        # 50ms slice budget under CI xdist CPU load before OP_Checkpoint finishes.
        res_a = await env.analytics_db.checkpoint_truncate_if_idle(
            t_now, budget_s=1.5, slice_ms=500
        )
        events_a.append("checkpoint_returned")
    finally:
        event.remove(env.analytics_db.engine.sync_engine, "checkout", _attach_trace_a)
        # Clear trace callback on pooled connection(s).
        async with env.analytics_db.analytics_session() as s_clr:
            sa_c = await s_clr.connection()
            raw_a = (await sa_c.get_raw_connection()).driver_connection
            await raw_a._execute(lambda: raw_a._conn.set_trace_callback(None))

    assert trace_fired_a[0] is True and len(acq_thread_a) == 1
    acq_thread_a[0].join(timeout=10.0)
    assert not acq_thread_a[0].is_alive()
    assert acq_outcome_a == ["acquired"]
    assert res_a is not None and res_a[0] == 0
    # Strict serialization: acquire_run could NOT commit until checkpoint released ckpt.lock!
    assert events_a.index("checkpoint_trace_entered") < events_a.index("acquire_committed")
    assert events_a.index("checkpoint_returned") <= events_a.index("acquire_committed") + 1

    # Clean up live lease from Part A before Part B.
    await expire_stale_runs(t_now + timedelta(minutes=5), db=env.analytics_db)

    # --- Part B: Pinned WAL reader + trace-hooked acquire_run right at PRAGMA wal_checkpoint(TRUNCATE):
    #     Slice 1 hits busy=1 (WAL NOT truncated!), releases ckpt.lock -> acquire_run commits live lease ->
    #     Slice 2 sees live lease & returns None with WAL STILL > 0 bytes (never truncated under live lease!).
    t_b = t_now + timedelta(minutes=6)
    reader = sqlite3.connect(env.analytics_path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM analytics_meta").fetchone()
    wal_b0 = await _grow_wal("trace_b")
    assert wal_b0 > 0

    trace_fired_b = [False]
    acq_outcome_b: list[str] = []
    acq_events_b: list[str] = []
    acq_thread_b: list[threading.Thread] = []

    def _attach_trace_b(dbapi_conn: Any, _rec: Any, _proxy: Any) -> None:
        raw_aio = getattr(dbapi_conn, "_connection", None)
        native = getattr(raw_aio, "_conn", None) if raw_aio is not None else None
        if native is None:
            return

        def _on_sql(sql: str) -> None:
            if "wal_checkpoint(TRUNCATE)" in sql and not trace_fired_b[0]:
                trace_fired_b[0] = True
                th = threading.Thread(
                    target=_run_acquire_bg,
                    args=("codes:trace_b_owner", t_b, acq_outcome_b, acq_events_b),
                )
                acq_thread_b.append(th)
                th.start()

        native.set_trace_callback(_on_sql)

    event.listen(env.analytics_db.engine.sync_engine, "checkout", _attach_trace_b)
    try:
        t0_b = time_mod.monotonic()
        res_b = await env.analytics_db.checkpoint_truncate_if_idle(t_b, budget_s=1.5)
        elapsed_b = time_mod.monotonic() - t0_b
    finally:
        event.remove(env.analytics_db.engine.sync_engine, "checkout", _attach_trace_b)
        async with env.analytics_db.analytics_session() as s_clr:
            sa_c = await s_clr.connection()
            raw_a = (await sa_c.get_raw_connection()).driver_connection
            await raw_a._execute(lambda: raw_a._conn.set_trace_callback(None))
        reader.execute("ROLLBACK")
        reader.close()

    assert trace_fired_b[0] is True and len(acq_thread_b) == 1
    acq_thread_b[0].join(timeout=10.0)
    assert acq_outcome_b == ["acquired"]
    assert res_b is None
    assert elapsed_b < 0.6
    # WAL MUST NOT have been truncated to 0 while the live lease exists!
    assert Path(f"{env.analytics_path}-wal").stat().st_size > 0


async def test_checkpoint_lease_probe_auth_error_propagates_and_logs_warning(
    env: JobTestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-141 LOW: SQLITE_AUTH fault inside progress-handler lease probe must raise and log warning."""
    import structlog.testing

    from app.core import analytics_db as adb_mod
    from app.scheduler import analytics_maintenance as maint_mod

    t_now = _cn_utc(SESSION_T, 16, 0)
    # Seed a WAL frame so WAL > 1 byte triggers checkpoint in run_prune_once.
    async with env.analytics_db.analytics_session() as sess:
        sess.add(AnalyticsMeta(key="auth_probe_seed", value=1))
        await sess.commit()

    real_connect = adb_mod.sqlite3.connect

    def _connect_with_auth_fault_on_progress(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        if kwargs.get("uri") and "mode=ro" in str(args[0]):
            kwargs = {**kwargs, "cached_statements": 0}
        conn = real_connect(*args, **kwargs)
        if kwargs.get("uri") and "mode=ro" in str(args[0]):
            # Allow the pre-TRUNCATE SELECT (call 1), then deny SELECT on daily_indicator_runs
            # on call 2+ (INSIDE _progress_cb during PRAGMA wal_checkpoint(TRUNCATE)!).
            select_count = [0]

            def _auth(action: int, arg1: Any, arg2: Any, db_name: Any, trigger: Any) -> int:
                if action == sqlite3.SQLITE_SELECT:
                    select_count[0] += 1
                    if select_count[0] >= 2:
                        return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(_auth)
        return conn

    monkeypatch.setattr(adb_mod.sqlite3, "connect", _connect_with_auth_fault_on_progress)
    monkeypatch.setattr(maint_mod, "WAL_HIGH_WATER_BYTES", 1)

    # (1) Direct call MUST raise sqlite3.DatabaseError (not silently return None / deadline!).
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        await env.analytics_db.checkpoint_truncate_if_idle(t_now, budget_s=1.5)

    # (2) run_prune_once catches it cleanly and emits structured warning `analytics.prune.checkpoint_failed`.
    with structlog.testing.capture_logs() as cap_logs:
        await maint_mod.run_prune_once(
            now=t_now,
            budget_s=2.0,
            analytics_db=env.analytics_db,
        )
    warn_events = [
        e for e in cap_logs if e.get("event") == "analytics.prune.checkpoint_failed"
    ]
    assert len(warn_events) == 1
    assert "not authorized" in str(warn_events[0].get("error", ""))


async def test_cold_sqlite_url_manager_and_async_connection_canonicalize_same_ckpt_lock(
    env: JobTestEnv,
) -> None:
    """T-144 #1 & T-145 L1: cold sqlite:/// manager, symlink, & AsyncConnection resolve identical ckpt.lock."""
    import threading
    import time as time_mod

    from sqlalchemy import event

    from app.core.analytics_db import resolve_ckpt_lock_path

    hot_lock = resolve_ckpt_lock_path(db=env.analytics_db)
    assert hot_lock is not None

    # Cold manager with `sqlite:///...` (never initialized yet!).
    cold_plain = AnalyticsDatabase(
        analytics_url=f"sqlite:///{env.analytics_path}",
        primary_url=f"sqlite+aiosqlite:///{env.primary_path}",
        rate_limit_db_path=str(env.rl_path),
    )
    assert cold_plain._engine_path is None
    assert resolve_ckpt_lock_path(db=cold_plain) == hot_lock

    # Cold manager pointing through a symlink resolves via realpath to the exact same ckpt.lock!
    sym_db = env.tmp_path / "analytics_symlink.db"
    sym_db.symlink_to(env.analytics_path)
    cold_sym = AnalyticsDatabase(
        analytics_url=f"sqlite:///{sym_db}",
        primary_url=f"sqlite+aiosqlite:///{env.primary_path}",
        rate_limit_db_path=str(env.rl_path),
    )
    assert resolve_ckpt_lock_path(db=cold_sym) == hot_lock

    # Caller-supplied session bound to an AsyncConnection (not AsyncEngine) resolves the exact same ckpt.lock!
    assert env.analytics_db.engine is not None
    async with env.analytics_db.engine.connect() as async_conn:
        conn_sess = AsyncSession(bind=async_conn, expire_on_commit=False)
        assert resolve_ckpt_lock_path(session=conn_sess) == hot_lock

    # Live race: hot manager runs checkpoint_truncate_if_idle under a pinned WAL reader while
    # trace hook triggers acquire_run on a COLD `sqlite:///...` manager -> serializes on the
    # same ckpt.lock and NEVER truncates WAL under the live lease!
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    reader = sqlite3.connect(env.analytics_path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM analytics_meta").fetchone()
    async with env.analytics_db.analytics_session() as sess:
        for i in range(60):
            sess.add(AnalyticsMeta(key=f"cold_race:{i}", value=i))
        await sess.commit()
    assert Path(f"{env.analytics_path}-wal").stat().st_size > 0

    trace_fired = [False]
    cold_outcomes: list[str] = []
    cold_threads: list[threading.Thread] = []

    def _run_cold_acquire() -> None:
        async def _go() -> None:
            cold_mgr = AnalyticsDatabase(
                analytics_url=f"sqlite:///{env.analytics_path}",
                primary_url=f"sqlite+aiosqlite:///{env.primary_path}",
                rate_limit_db_path=str(env.rl_path),
            )
            assert cold_mgr._engine_path is None  # Cold before acquire_run!
            try:
                res = await acquire_run(
                    SESSION_T, "codes:cold_race_owner", "cn", t_now, win_end, 3600, db=cold_mgr
                )
                cold_outcomes.append(res.outcome)
            finally:
                await cold_mgr.dispose_analytics_engine()

        asyncio.run(_go())

    def _attach_cold_trace(dbapi_conn: Any, _rec: Any, _proxy: Any) -> None:
        raw_aio = getattr(dbapi_conn, "_connection", None)
        native = getattr(raw_aio, "_conn", None) if raw_aio is not None else None
        if native is None:
            return

        def _on_sql(sql: str) -> None:
            if "wal_checkpoint(TRUNCATE)" in sql and not trace_fired[0]:
                trace_fired[0] = True
                th = threading.Thread(target=_run_cold_acquire)
                cold_threads.append(th)
                th.start()

        native.set_trace_callback(_on_sql)

    event.listen(env.analytics_db.engine.sync_engine, "checkout", _attach_cold_trace)
    try:
        t0 = time_mod.monotonic()
        ckpt_res = await env.analytics_db.checkpoint_truncate_if_idle(t_now, budget_s=1.5)
        elapsed = time_mod.monotonic() - t0
    finally:
        event.remove(env.analytics_db.engine.sync_engine, "checkout", _attach_cold_trace)
        async with env.analytics_db.analytics_session() as s_clr:
            sa_c = await s_clr.connection()
            raw_a = (await sa_c.get_raw_connection()).driver_connection
            await raw_a._execute(lambda: raw_a._conn.set_trace_callback(None))
        reader.execute("ROLLBACK")
        reader.close()

    assert trace_fired[0] is True and len(cold_threads) == 1
    cold_threads[0].join(timeout=10.0)
    assert cold_outcomes == ["acquired"]
    assert ckpt_res is None
    assert elapsed < 0.8
    assert Path(f"{env.analytics_path}-wal").stat().st_size > 0


async def test_checkpoint_lock_ex_hold_bounded_when_one_slot_pool_occupied(
    env: JobTestEnv,
) -> None:
    """T-144 #2: occupied 1-slot pool must NOT hold LOCK_EX beyond ~slice_ms (~50ms)."""
    import time as time_mod

    one_slot_adb = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{env.analytics_path}",
        primary_url=f"sqlite+aiosqlite:///{env.primary_path}",
        rate_limit_db_path=str(env.rl_path),
        pool_size=1,
        max_overflow=0,
    )
    peer_adb = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{env.analytics_path}",
        primary_url=f"sqlite+aiosqlite:///{env.primary_path}",
        rate_limit_db_path=str(env.rl_path),
    )
    assert await one_slot_adb.init_analytics_db() is True
    assert await peer_adb.init_analytics_db() is True

    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    slot_held = asyncio.Event()

    async def _occupy_sole_slot() -> None:
        async with one_slot_adb.analytics_session() as s:
            await s.execute(text("SELECT 1"))
            slot_held.set()
            await asyncio.sleep(0.18)  # Occupy sole slot for 180 ms!

    try:
        holder_task = asyncio.create_task(_occupy_sole_slot())
        await slot_held.wait()

        ckpt_task = asyncio.create_task(
            one_slot_adb.checkpoint_truncate_if_idle(t_now, budget_s=0.60, slice_ms=50)
        )
        await asyncio.sleep(0.01)

        # Peer acquire_run (on the SAME ckpt.lock!) must NOT wait 180ms for the occupied 1-slot pool;
        # LOCK_EX releases at ~50ms on slice_deadline pool timeout so acquire_run finishes well under 120ms!
        t_acq0 = time_mod.monotonic()
        acq_res = await acquire_run(
            SESSION_T, "codes:one_slot_acquirer", "cn", t_now, win_end, 3600, db=peer_adb
        )
        acq_elapsed = time_mod.monotonic() - t_acq0

        ckpt_res = await ckpt_task
        await holder_task

        assert acq_res.outcome == "acquired"
        assert acq_elapsed < 0.13
        assert ckpt_res is None
    finally:
        await one_slot_adb.dispose_analytics_engine()
        await peer_adb.dispose_analytics_engine()


async def test_acquire_run_unwinds_preexisting_session_writer_tx_before_ckpt_lock_sh(
    env: JobTestEnv,
) -> None:
    """T-144 #3: caller-supplied session holding SQLite writer lock rolls back BEFORE LOCK_SH (no AB-BA deadlock)."""
    import time as time_mod

    from app.core.analytics_db import checkpoint_flock, resolve_ckpt_lock_path

    lock_path = resolve_ckpt_lock_path(db=env.analytics_db)
    assert lock_path is not None
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    ex_acquired = asyncio.Event()
    writer_tx_started = asyncio.Event()
    ex_write_done = [False]

    async def _hold_ex_and_write_sqlite() -> None:
        # Holds LOCK_EX, waits until caller session holds SQLite writer lock, THEN attempts
        # its own SQLite BEGIN IMMEDIATE (AB-BA cycle if acquire_run kept the SQLite lock!).
        async with checkpoint_flock(lock_path, shared=False):
            ex_acquired.set()
            await writer_tx_started.wait()
            async with env.analytics_db.analytics_session() as s2:
                await s2.execute(text("BEGIN IMMEDIATE"))
                await s2.execute(
                    text(
                        "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('ex_holder_ok', 1)"
                    )
                )
                await s2.execute(text("COMMIT"))
                ex_write_done[0] = True

    ex_task = asyncio.create_task(_hold_ex_and_write_sqlite())
    await ex_acquired.wait()

    t0 = time_mod.monotonic()
    async with env.analytics_db.analytics_session() as caller_sess:
        # Caller starts an uncommitted SQLite writer transaction on `caller_sess` BEFORE calling acquire_run!
        await caller_sess.execute(text("BEGIN IMMEDIATE"))
        await caller_sess.execute(
            text("INSERT INTO analytics_meta (key, value) VALUES ('should_rollback', 99)")
        )
        assert caller_sess.in_transaction()
        writer_tx_started.set()
        await asyncio.sleep(0.01)

        # Must roll back `caller_sess` BEFORE polling LOCK_SH, immediately unblocking `ex_task`!
        acq_res = await acquire_run(
            SESSION_T,
            "codes:preexisting_tx",
            "cn",
            t_now,
            win_end,
            3600,
            session=caller_sess,
            deadline=time_mod.monotonic() + 2.0,
        )
    await ex_task
    elapsed = time_mod.monotonic() - t0

    assert ex_write_done[0] is True
    assert acq_res.outcome == "acquired"
    assert elapsed < 0.6
    async with env.analytics_db.analytics_session() as check_s:
        assert await check_s.get(AnalyticsMeta, "ex_holder_ok") is not None
        assert await check_s.get(AnalyticsMeta, "should_rollback") is None


async def test_ckpt_lock_path_preserves_percent3f_filename_and_serializes_race(
    tmp_path: Path,
) -> None:
    """T-147 #4a: file: URI with %3F in filename resolves to identical ckpt.lock across hot/cold/conn and matches PRAGMA database_list."""
    import os
    import time as time_mod

    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.core.analytics_db import checkpoint_flock, resolve_ckpt_lock_path
    from app.core.config import sqlite_url_to_path

    primary_db = tmp_path / "primary.db"
    rl_db = tmp_path / "rl.db"
    uri_sync = f"sqlite:///file:{tmp_path}/real%3Farb=yes.db?uri=true"
    uri_async = f"sqlite+aiosqlite:///file:{tmp_path}/real%3Farb=yes.db?uri=true"
    wrong_lock = tmp_path / "real.ckpt.lock"

    hot_adb = AnalyticsDatabase(
        analytics_url=uri_sync,
        primary_url=f"sqlite+aiosqlite:///{primary_db}",
        rate_limit_db_path=str(rl_db),
    )
    cold_sync = AnalyticsDatabase(
        analytics_url=uri_sync,
        primary_url=f"sqlite+aiosqlite:///{primary_db}",
        rate_limit_db_path=str(rl_db),
    )
    cold_async = AnalyticsDatabase(
        analytics_url=uri_async,
        primary_url=f"sqlite+aiosqlite:///{primary_db}",
        rate_limit_db_path=str(rl_db),
    )
    uri_eng = create_async_engine(uri_async)
    try:
        assert await hot_adb.init_analytics_db() is True

        async with hot_adb.analytics_session() as hot_s:
            rows = (await hot_s.execute(text("PRAGMA database_list"))).all()
            actual_db = rows[0][2]
            hot_sess_lock = resolve_ckpt_lock_path(session=hot_s)

        assert actual_db == str(tmp_path / "real?arb=yes.db")
        expected_lock = Path(f"{os.path.realpath(actual_db)}.ckpt.lock")
        assert expected_lock != wrong_lock

        sym = tmp_path / "sym_link.db"
        os.symlink(actual_db, sym)
        sym_adb = AnalyticsDatabase(
            analytics_url=f"sqlite:///{sym}",
            primary_url=f"sqlite+aiosqlite:///{primary_db}",
            rate_limit_db_path=str(rl_db),
        )

        assert hot_adb._engine is not None
        async with hot_adb._engine.connect() as hot_conn:
            conn_lock = resolve_ckpt_lock_path(session=AsyncSession(bind=hot_conn))
        async with uri_eng.connect() as uri_conn:
            uri_rows = (await uri_conn.execute(text("PRAGMA database_list"))).all()
            assert uri_rows[0][2] == actual_db
            uri_conn_lock = resolve_ckpt_lock_path(session=AsyncSession(bind=uri_conn))

        for resolved in (
            resolve_ckpt_lock_path(db=hot_adb),
            resolve_ckpt_lock_path(db=cold_sync),
            resolve_ckpt_lock_path(db=cold_async),
            resolve_ckpt_lock_path(db=sym_adb),
            hot_sess_lock,
            conn_lock,
            uri_conn_lock,
        ):
            assert resolved == expected_lock

        assert sqlite_url_to_path("sqlite:///:memory:") is None
        assert sqlite_url_to_path("sqlite:///file:mem?mode=memory&cache=shared&uri=true") is None

        # Live serialization proof: while LOCK_EX is held on expected_lock, acquire_run on
        # a connection-bound AsyncSession from hot_adb._engine MUST serialize on expected_lock
        # (never bypass via the truncated `real.ckpt.lock` path).
        t_now = _cn_utc(SESSION_T, 16, 0)
        win_end = _cn_utc(date(2026, 4, 21), 0, 0)
        ex_held = asyncio.Event()
        release_ex = asyncio.Event()

        async def _hold_ex() -> None:
            async with checkpoint_flock(expected_lock, shared=False):
                ex_held.set()
                await release_ex.wait()

        holder = asyncio.create_task(_hold_ex())
        await ex_held.wait()
        try:
            async with hot_adb._engine.connect() as conn_for_acq:
                conn_sess = AsyncSession(bind=conn_for_acq)
                acq_task = asyncio.create_task(
                    acquire_run(
                        SESSION_T,
                        "codes:percent3f_conn",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        session=conn_sess,
                        deadline=time_mod.monotonic() + 2.0,
                    )
                )
                await asyncio.sleep(0.06)
                assert not acq_task.done(), "acquire_run bypassed expected_lock via lossy URL path!"
                release_ex.set()
                acq_res = await acq_task
                assert acq_res.outcome == "acquired"
        finally:
            release_ex.set()
            await holder

        # Checkpoint while the %3F run lease is live must skip cleanly and NEVER create real.ckpt.lock.
        assert await hot_adb.checkpoint_truncate_if_idle(t_now, budget_s=0.30, slice_ms=30) is None
        assert not wrong_lock.exists()
    finally:
        await uri_eng.dispose()
        await hot_adb.dispose_analytics_engine()
        await cold_sync.dispose_analytics_engine()
        await cold_async.dispose_analytics_engine()


async def test_acquire_run_rejects_externally_owned_connection_tx_before_ckpt_lock_sh(
    env: JobTestEnv,
) -> None:
    """T-147 #4c: externally-owned active AsyncConnection transactions are rejected BEFORE LOCK_SH."""
    import time as time_mod

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.analytics_db import checkpoint_flock, resolve_ckpt_lock_path

    lock_path = resolve_ckpt_lock_path(db=env.analytics_db)
    assert lock_path is not None
    assert env.analytics_db._engine is not None
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    # Hold LOCK_EX across all rejection probes so any attempt to wait on LOCK_SH would
    # block for 1.5s / fail with DbBusyError instead of failing fast with RuntimeError.
    async with checkpoint_flock(lock_path, shared=False):
        # (a) Plain AsyncSession(bind=conn) inside engine.begin() (session.in_transaction() is False)
        async with env.analytics_db._engine.begin() as conn_a:
            await conn_a.execute(
                text("INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('ext_a', 1)")
            )
            sess_a = AsyncSession(bind=conn_a)
            assert not sess_a.in_transaction()
            assert conn_a.in_transaction()
            t0 = time_mod.monotonic()
            with pytest.raises(RuntimeError, match="active external transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:ext_a",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_a,
                    deadline=time_mod.monotonic() + 1.5,
                )
            assert time_mod.monotonic() - t0 < 0.8
            assert conn_a.in_transaction()

        # (b) Raw BEGIN IMMEDIATE on AsyncConnection + AsyncSession(bind=conn)
        async with env.analytics_db._engine.connect() as conn_b:
            await conn_b.execute(text("BEGIN IMMEDIATE"))
            await conn_b.execute(
                text("INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('ext_b', 2)")
            )
            sess_b = AsyncSession(bind=conn_b)
            t0 = time_mod.monotonic()
            with pytest.raises(RuntimeError, match="active external transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:ext_b",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_b,
                    deadline=time_mod.monotonic() + 1.5,
                )
            assert time_mod.monotonic() - t0 < 0.8
            assert conn_b.in_transaction()
            await conn_b.execute(text("ROLLBACK"))

        # (c) Savepoint-joined AsyncSession(bind=conn, join_transaction_mode='create_savepoint')
        async with env.analytics_db._engine.begin() as conn_c:
            await conn_c.execute(
                text("INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('ext_c_outer', 3)")
            )
            sess_c = AsyncSession(bind=conn_c, join_transaction_mode="create_savepoint")
            await sess_c.execute(
                text("INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('ext_c_sp', 4)")
            )
            assert sess_c.in_transaction()
            assert conn_c.in_nested_transaction()
            t0 = time_mod.monotonic()
            with pytest.raises(RuntimeError, match="active external transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:ext_c",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_c,
                    deadline=time_mod.monotonic() + 1.5,
                )
            assert time_mod.monotonic() - t0 < 0.8
            assert conn_c.in_transaction()

        # (d) Default conditional_savepoint AsyncSession(bind=conn) after session write on external begin()
        async with env.analytics_db._engine.begin() as conn_d:
            await conn_d.execute(
                text("INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('ext_d_outer', 5)")
            )
            sess_d = AsyncSession(bind=conn_d)
            await sess_d.execute(
                text("INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('ext_d_inner', 6)")
            )
            assert sess_d.in_transaction()
            assert conn_d.in_transaction()
            t0 = time_mod.monotonic()
            with pytest.raises(RuntimeError, match="active external transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:ext_d",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_d,
                    deadline=time_mod.monotonic() + 1.5,
                )
            assert time_mod.monotonic() - t0 < 0.8
            assert conn_d.in_transaction()

    # Outer transactions in (a), (c), (d) remained intact and committed cleanly;
    # and an idle connection-bound session (with a session-owned write) still unwinds and succeeds.
    async with env.analytics_db.analytics_session() as check_s:
        assert await check_s.get(AnalyticsMeta, "ext_a") is not None
        assert await check_s.get(AnalyticsMeta, "ext_b") is None
        assert await check_s.get(AnalyticsMeta, "ext_c_outer") is not None
        assert await check_s.get(AnalyticsMeta, "ext_d_outer") is not None

    async with env.analytics_db._engine.connect() as idle_conn:
        idle_sess = AsyncSession(bind=idle_conn)
        await idle_sess.execute(
            text("INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('own_conn_rb', 7)")
        )
        res_ok = await acquire_run(
            SESSION_T,
            "codes:idle_conn_ok",
            "cn",
            t_now,
            win_end,
            3600,
            session=idle_sess,
            deadline=time_mod.monotonic() + 2.0,
        )
        assert res_ok.outcome == "acquired"
    async with env.analytics_db.analytics_session() as check_s2:
        assert await check_s2.get(AnalyticsMeta, "own_conn_rb") is None


async def test_mixed_db_and_session_lock_identity_invariant(
    tmp_path: Path,
) -> None:
    """T-150 #4a: mismatched db= + session= fails closed (ValueError); matching db= + session= serializes on session's lock."""
    import time as time_mod

    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.core.analytics_db import checkpoint_flock, resolve_ckpt_lock_path

    primary_db = tmp_path / "primary.db"
    rl_db = tmp_path / "rl.db"
    db_a_path = tmp_path / "analytics_a.db"
    db_b_path = tmp_path / "analytics_b.db"

    adb_a = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{db_a_path}",
        primary_url=f"sqlite+aiosqlite:///{primary_db}",
        rate_limit_db_path=str(rl_db),
    )
    adb_b = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{db_b_path}",
        primary_url=f"sqlite+aiosqlite:///{primary_db}",
        rate_limit_db_path=str(rl_db),
    )
    cold_b = AnalyticsDatabase(
        analytics_url=f"sqlite:///{db_b_path}",
        primary_url=f"sqlite+aiosqlite:///{primary_db}",
        rate_limit_db_path=str(rl_db),
    )
    mem_eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    try:
        assert await adb_a.init_analytics_db() is True
        assert await adb_b.init_analytics_db() is True
        lock_a = resolve_ckpt_lock_path(db=adb_a)
        lock_b = resolve_ckpt_lock_path(db=adb_b)
        assert lock_a is not None and lock_b is not None and lock_a != lock_b

        # Mismatched db=adb_a + session from adb_b (both engine-bound and connection-bound)
        # must fail closed with ValueError BEFORE taking any lock or writing to either DB.
        async with checkpoint_flock(lock_a, shared=False):
            async with adb_b.analytics_session() as sess_b:
                with pytest.raises(ValueError, match="mismatched db and session"):
                    resolve_ckpt_lock_path(db=adb_a, session=sess_b)
                t0 = time_mod.monotonic()
                with pytest.raises(ValueError, match="mismatched db and session"):
                    await acquire_run(
                        SESSION_T,
                        "codes:mismatch_eng",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        db=adb_a,
                        session=sess_b,
                        deadline=time_mod.monotonic() + 1.5,
                    )
                assert time_mod.monotonic() - t0 < 0.8

            assert adb_b._engine is not None
            async with adb_b._engine.connect() as conn_b:
                conn_sess_b = AsyncSession(bind=conn_b)
                with pytest.raises(ValueError, match="mismatched db and session"):
                    await acquire_run(
                        SESSION_T,
                        "codes:mismatch_conn",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        db=adb_a,
                        session=conn_sess_b,
                        deadline=time_mod.monotonic() + 1.5,
                    )

            # File db + :memory: session also fails closed.
            async with AsyncSession(mem_eng) as mem_sess:
                with pytest.raises(ValueError, match="mismatched db and session"):
                    resolve_ckpt_lock_path(db=adb_a, session=mem_sess)

        # Neither DB received any run row from the rejected mismatched calls.
        for mgr in (adb_a, adb_b):
            async with mgr.analytics_session() as chk:
                count = (await chk.execute(text("SELECT COUNT(*) FROM daily_indicator_runs"))).scalar_one()
                assert count == 0

        # Matching cold_b + sess_b serializes on sess_b's canonical lock_b.
        ex_held = asyncio.Event()
        release_ex = asyncio.Event()

        async def _hold_b() -> None:
            async with checkpoint_flock(lock_b, shared=False):
                ex_held.set()
                await release_ex.wait()

        holder = asyncio.create_task(_hold_b())
        await ex_held.wait()
        try:
            async with adb_b.analytics_session() as sess_b_ok:
                assert resolve_ckpt_lock_path(db=cold_b, session=sess_b_ok) == lock_b
                acq_task = asyncio.create_task(
                    acquire_run(
                        SESSION_T,
                        "codes:match_ok",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        db=cold_b,
                        session=sess_b_ok,
                        deadline=time_mod.monotonic() + 2.0,
                    )
                )
                await asyncio.sleep(0.06)
                assert not acq_task.done()
                release_ex.set()
                res = await acq_task
                assert res.outcome == "acquired"
        finally:
            release_ex.set()
            await holder
    finally:
        await mem_eng.dispose()
        await adb_a.dispose_analytics_engine()
        await adb_b.dispose_analytics_engine()
        await cold_b.dispose_analytics_engine()


async def test_acquire_run_rejects_driver_begin_immediate_before_session_sql(
    env: JobTestEnv,
) -> None:
    """T-150 #4c defect 1: driver-started BEGIN IMMEDIATE before first Session SQL (normal & AUTOCOMMIT) rejects before LOCK_SH with outer marker intact."""
    import time as time_mod

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.analytics_db import checkpoint_flock, resolve_ckpt_lock_path

    lock_path = resolve_ckpt_lock_path(db=env.analytics_db)
    assert lock_path is not None
    assert env.analytics_db._engine is not None
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    # Hold LOCK_EX across both probes so any LOCK_SH poll would block 1.5s / fail with DbBusyError.
    async with checkpoint_flock(lock_path, shared=False):
        # (a) Normal mode: driver starts BEGIN IMMEDIATE + writes outer marker BEFORE first Session SQL.
        async with env.analytics_db._engine.connect() as conn_norm:
            raw_norm = await conn_norm.get_raw_connection()
            drv_norm = raw_norm.driver_connection
            await drv_norm.execute("BEGIN IMMEDIATE")
            await drv_norm.execute(
                "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('drv_norm_outer', 11)"
            )
            sess_norm = AsyncSession(bind=conn_norm)
            await sess_norm.execute(text("SELECT 1"))
            assert sess_norm.in_transaction()
            # Even after a savepoint rollback inside the wrapped native tx, outer remains external.
            sp = await sess_norm.begin_nested()
            await sess_norm.execute(
                text("INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('drv_norm_sp', 12)")
            )
            await sp.rollback()

            t0 = time_mod.monotonic()
            with pytest.raises(RuntimeError, match="active external transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:drv_norm",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_norm,
                    deadline=time_mod.monotonic() + 1.5,
                )
            assert time_mod.monotonic() - t0 < 0.8
            # Outer native marker survived untouched and commits cleanly.
            await drv_norm.execute("COMMIT")

        # (b) AUTOCOMMIT mode: driver starts BEGIN IMMEDIATE + writes outer marker BEFORE first Session SQL.
        async with env.analytics_db._engine.connect() as conn_base:
            conn_ac = await conn_base.execution_options(isolation_level="AUTOCOMMIT")
            raw_ac = await conn_ac.get_raw_connection()
            drv_ac = raw_ac.driver_connection
            await drv_ac.execute("BEGIN IMMEDIATE")
            await drv_ac.execute(
                "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('drv_ac_outer', 22)"
            )
            sess_ac = AsyncSession(bind=conn_ac)
            await sess_ac.execute(text("SELECT 1"))
            assert sess_ac.in_transaction()

            t0 = time_mod.monotonic()
            with pytest.raises(RuntimeError, match="active external transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:drv_ac",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_ac,
                    deadline=time_mod.monotonic() + 1.5,
                )
            assert time_mod.monotonic() - t0 < 0.8
            await drv_ac.execute("COMMIT")

    async with env.analytics_db.analytics_session() as check_s:
        row_norm = await check_s.get(AnalyticsMeta, "drv_norm_outer")
        row_sp = await check_s.get(AnalyticsMeta, "drv_norm_sp")
        row_ac = await check_s.get(AnalyticsMeta, "drv_ac_outer")
        assert row_norm is not None and row_norm.value == 11
        assert row_sp is None
        assert row_ac is not None and row_ac.value == 22


async def test_acquire_run_unwinds_session_owned_nested_writer_before_ckpt_lock_sh(
    env: JobTestEnv,
) -> None:
    """T-150 #4c defect 2: session-owned root + begin_nested() unwinds cleanly BEFORE LOCK_SH (no AB-BA deadlock)."""
    import time as time_mod

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.analytics_db import checkpoint_flock, resolve_ckpt_lock_path

    lock_path = resolve_ckpt_lock_path(db=env.analytics_db)
    assert lock_path is not None
    assert env.analytics_db._engine is not None
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    for label, use_conn_bind in (("conn_nested", True), ("eng_nested", False)):
        ex_acquired = asyncio.Event()
        writer_started = asyncio.Event()
        ex_write_ok = [False]

        async def _hold_ex_and_write(
            _label: str = label,
            _ex_acq: asyncio.Event = ex_acquired,
            _w_start: asyncio.Event = writer_started,
            _ok: list[bool] = ex_write_ok,
        ) -> None:
            async with checkpoint_flock(lock_path, shared=False):
                _ex_acq.set()
                await _w_start.wait()
                async with env.analytics_db.analytics_session() as s2:
                    await s2.execute(text("BEGIN IMMEDIATE"))
                    await s2.execute(
                        text(
                            "INSERT OR REPLACE INTO analytics_meta (key, value) "
                            "VALUES (:k, 1)"
                        ),
                        {"k": f"ex_ok_{_label}"},
                    )
                    await s2.execute(text("COMMIT"))
                    _ok[0] = True

        ex_task = asyncio.create_task(_hold_ex_and_write())
        await ex_acquired.wait()
        t0 = time_mod.monotonic()

        if use_conn_bind:
            async with env.analytics_db._engine.connect() as conn:
                sess = AsyncSession(bind=conn)
                await sess.execute(
                    text(
                        "INSERT INTO analytics_meta (key, value) VALUES (:k, 1)"
                    ),
                    {"k": f"root_{label}"},
                )
                await sess.begin_nested()
                await sess.execute(
                    text(
                        "INSERT INTO analytics_meta (key, value) VALUES (:k, 2)"
                    ),
                    {"k": f"sp1_{label}"},
                )
                await sess.begin_nested()
                await sess.execute(
                    text(
                        "INSERT INTO analytics_meta (key, value) VALUES (:k, 3)"
                    ),
                    {"k": f"sp2_{label}"},
                )
                assert sess.in_nested_transaction()
                writer_started.set()
                await asyncio.sleep(0.01)
                acq_res = await acquire_run(
                    SESSION_T,
                    f"codes:{label}",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess,
                    deadline=time_mod.monotonic() + 2.0,
                )
        else:
            async with env.analytics_db.analytics_session() as sess:
                await sess.execute(
                    text(
                        "INSERT INTO analytics_meta (key, value) VALUES (:k, 1)"
                    ),
                    {"k": f"root_{label}"},
                )
                await sess.begin_nested()
                await sess.execute(
                    text(
                        "INSERT INTO analytics_meta (key, value) VALUES (:k, 2)"
                    ),
                    {"k": f"sp1_{label}"},
                )
                assert sess.in_nested_transaction()
                writer_started.set()
                await asyncio.sleep(0.01)
                acq_res = await acquire_run(
                    SESSION_T,
                    f"codes:{label}",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess,
                    deadline=time_mod.monotonic() + 2.0,
                )

        await ex_task
        elapsed = time_mod.monotonic() - t0
        assert ex_write_ok[0] is True
        assert acq_res.outcome == "acquired"
        assert elapsed < 0.6

        async with env.analytics_db.analytics_session() as chk:
            assert await chk.get(AnalyticsMeta, f"ex_ok_{label}") is not None
            assert await chk.get(AnalyticsMeta, f"root_{label}") is None
            assert await chk.get(AnalyticsMeta, f"sp1_{label}") is None
            assert await chk.get(AnalyticsMeta, f"sp2_{label}") is None


async def test_routing_session_bind_resolution_and_fail_closed(
    tmp_path: Path,
) -> None:
    """T-153 #4a: routing Session prefers get_bind(), fails closed on mismatch, and locks routed writer bind when matching."""
    import time as time_mod

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session as SyncSession

    from app.core.analytics_db import checkpoint_flock, resolve_ckpt_lock_path
    from app.crud.daily_indicator import finish_run, record_non_session
    from app.models.analytics.daily_indicator import DailyIndicatorRun

    primary_db = tmp_path / "primary.db"
    rl_db = tmp_path / "rl.db"
    adb_a = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{tmp_path / 'route_a.db'}",
        primary_url=f"sqlite+aiosqlite:///{primary_db}",
        rate_limit_db_path=str(rl_db),
    )
    adb_b = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{tmp_path / 'route_b.db'}",
        primary_url=f"sqlite+aiosqlite:///{primary_db}",
        rate_limit_db_path=str(rl_db),
    )
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    try:
        assert await adb_a.init_analytics_db() is True
        assert await adb_b.init_analytics_db() is True
        assert adb_a._engine is not None and adb_b._engine is not None
        lock_a = resolve_ckpt_lock_path(db=adb_a)
        lock_b = resolve_ckpt_lock_path(db=adb_b)
        assert lock_a is not None and lock_b is not None and lock_a != lock_b

        eng_a_sync = adb_a._engine.sync_engine
        eng_b_sync = adb_b._engine.sync_engine

        class _RouteRunsToBSession(SyncSession):
            def get_bind(self, mapper=None, clause=None, **kw):
                if mapper is not None or (
                    clause is not None and "daily_indicator_runs" in str(clause)
                ):
                    return eng_b_sync
                return super().get_bind(mapper=mapper, clause=clause, **kw)

        class _AllToBSession(SyncSession):
            def get_bind(self, mapper=None, clause=None, **kw):
                return eng_b_sync

        class _SplitBrainSession(SyncSession):
            def get_bind(self, mapper=None, clause=None, **kw):
                if mapper is not None or (
                    clause is not None and "daily_indicator_runs" in str(clause)
                ):
                    return eng_b_sync
                return eng_a_sync

        # (a) Mismatched routing Session where session.bind == adb_a == db= while get_bind routes to adb_b.
        async with checkpoint_flock(lock_a, shared=False):
            async with AsyncSession(
                bind=adb_a._engine, sync_session_class=_RouteRunsToBSession
            ) as sess_bad:
                with pytest.raises(ValueError, match="mismatched session bindings"):
                    resolve_ckpt_lock_path(
                        db=adb_a,
                        session=sess_bad,
                        mapper=DailyIndicatorRun,
                        clause=DailyIndicatorRun.__table__,
                    )
                t0 = time_mod.monotonic()
                with pytest.raises(ValueError, match="mismatched session bindings"):
                    await acquire_run(
                        SESSION_T,
                        "codes:route_mismatch",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        db=adb_a,
                        session=sess_bad,
                        deadline=time_mod.monotonic() + 1.5,
                    )
                assert time_mod.monotonic() - t0 < 0.8
                with pytest.raises(ValueError, match="mismatched session bindings"):
                    await acquire_run(
                        SESSION_T,
                        "codes:route_mismatch_nodb",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        session=sess_bad,
                    )
                with pytest.raises(ValueError, match="mismatched session bindings"):
                    await record_non_session(
                        SESSION_T,
                        "codes:route_non_sess",
                        "cn",
                        t_now,
                        db=adb_a,
                        session=sess_bad,
                    )
                with pytest.raises(ValueError, match="mismatched session bindings"):
                    await finish_run(
                        1,
                        "tok",
                        t_now,
                        db=adb_a,
                        session=sess_bad,
                    )

            # Split-brain routing (session.bind=None, default -> A, DailyIndicatorRun -> B) also fails closed.
            async with AsyncSession(sync_session_class=_SplitBrainSession) as sess_split:
                with pytest.raises(ValueError, match="mismatched session bindings"):
                    await acquire_run(
                        SESSION_T,
                        "codes:route_split",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        session=sess_split,
                    )

            # AllToB with conflicting db=adb_a also fails closed.
            async with AsyncSession(sync_session_class=_AllToBSession) as sess_all_b:
                with pytest.raises(ValueError, match="mismatched db and session"):
                    await acquire_run(
                        SESSION_T,
                        "codes:route_allb_wrong_db",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        db=adb_a,
                        session=sess_all_b,
                    )

        for mgr in (adb_a, adb_b):
            async with mgr.analytics_session() as chk:
                assert (
                    await chk.execute(text("SELECT COUNT(*) FROM daily_indicator_runs"))
                ).scalar_one() == 0

        # (b) Matching AllToB routing Session (no .bind) resolves lock_b and serializes on lock_b.
        ex_held = asyncio.Event()
        release_ex = asyncio.Event()

        async def _hold_b() -> None:
            async with checkpoint_flock(lock_b, shared=False):
                ex_held.set()
                await release_ex.wait()

        holder = asyncio.create_task(_hold_b())
        await ex_held.wait()
        try:
            async with AsyncSession(sync_session_class=_AllToBSession) as sess_ok:
                assert (
                    resolve_ckpt_lock_path(
                        db=adb_b,
                        session=sess_ok,
                        mapper=DailyIndicatorRun,
                        clause=DailyIndicatorRun.__table__,
                    )
                    == lock_b
                )
                acq_task = asyncio.create_task(
                    acquire_run(
                        SESSION_T,
                        "codes:route_match_b",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        db=adb_b,
                        session=sess_ok,
                        deadline=time_mod.monotonic() + 2.0,
                    )
                )
                await asyncio.sleep(0.06)
                assert not acq_task.done()
                release_ex.set()
                res = await acq_task
                assert res.outcome == "acquired"
        finally:
            release_ex.set()
            await holder

        async with adb_a.analytics_session() as chk_a:
            assert (
                await chk_a.execute(text("SELECT COUNT(*) FROM daily_indicator_runs"))
            ).scalar_one() == 0
        async with adb_b.analytics_session() as chk_b:
            assert (
                await chk_b.execute(text("SELECT COUNT(*) FROM daily_indicator_runs"))
            ).scalar_one() == 1
    finally:
        await adb_a.dispose_analytics_engine()
        await adb_b.dispose_analytics_engine()


async def test_acquire_run_rejects_driver_begin_immediate_after_session_connection(
    env: JobTestEnv,
) -> None:
    """T-153 #4c part 1 + T-154 L1: driver BEGIN IMMEDIATE after await session.connection() rejects before rollback/LOCK_SH with outer marker intact."""
    import sqlite3
    import time as time_mod

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.analytics_db import (
        checkpoint_flock,
        resolve_ckpt_lock_path,
        sync_conn_raw_sqlite_in_tx,
    )

    # T-154 L1: closed/faulty native handle check must never raise.
    closed_sqlite = sqlite3.connect(":memory:")
    closed_sqlite.close()

    class _ClosedProxy:
        closed = False
        invalidated = False

        class _dbapi_connection:
            class driver_connection:
                _conn = closed_sqlite

    assert sync_conn_raw_sqlite_in_tx(_ClosedProxy()) is False

    lock_path = resolve_ckpt_lock_path(db=env.analytics_db)
    assert lock_path is not None
    assert env.analytics_db._engine is not None
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    # Hold LOCK_EX across all probes so any attempt to poll LOCK_SH fails slow with DbBusyError.
    async with checkpoint_flock(lock_path, shared=False):
        # (a) Engine-bound session: await session.connection() creates logical root (no SQL),
        #     THEN raw driver starts BEGIN IMMEDIATE + writes outer marker.
        async with env.analytics_db.analytics_session() as sess_a:
            conn_a = await sess_a.connection()
            raw_a = await conn_a.get_raw_connection()
            drv_a = raw_a.driver_connection
            await drv_a.execute("BEGIN IMMEDIATE")
            await drv_a.execute(
                "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('after_conn_norm', 31)"
            )
            t0 = time_mod.monotonic()
            with pytest.raises(RuntimeError, match="active external native transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:after_conn_a",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_a,
                    deadline=time_mod.monotonic() + 1.5,
                )
            assert time_mod.monotonic() - t0 < 0.8
            await drv_a.execute("COMMIT")

        # (b) Same sequence + Session SELECT 1 after driver BEGIN IMMEDIATE.
        async with env.analytics_db.analytics_session() as sess_b:
            conn_b = await sess_b.connection()
            raw_b = await conn_b.get_raw_connection()
            drv_b = raw_b.driver_connection
            await drv_b.execute("BEGIN IMMEDIATE")
            await drv_b.execute(
                "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('after_conn_select', 32)"
            )
            await sess_b.execute(text("SELECT 1"))
            t0 = time_mod.monotonic()
            with pytest.raises(RuntimeError, match="active external native transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:after_conn_b",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_b,
                    deadline=time_mod.monotonic() + 1.5,
                )
            assert time_mod.monotonic() - t0 < 0.8
            await drv_b.execute("COMMIT")

        # (c) Connection-bound AUTOCOMMIT session: await session.connection() -> raw driver BEGIN IMMEDIATE.
        async with env.analytics_db._engine.connect() as conn_base:
            conn_ac = await conn_base.execution_options(isolation_level="AUTOCOMMIT")
            sess_c = AsyncSession(bind=conn_ac)
            conn_c = await sess_c.connection()
            raw_c = await conn_c.get_raw_connection()
            drv_c = raw_c.driver_connection
            await drv_c.execute("BEGIN IMMEDIATE")
            await drv_c.execute(
                "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('after_conn_ac', 33)"
            )
            t0 = time_mod.monotonic()
            with pytest.raises(RuntimeError, match="active external transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:after_conn_c",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_c,
                    deadline=time_mod.monotonic() + 1.5,
                )
            assert time_mod.monotonic() - t0 < 0.8
            await drv_c.execute("COMMIT")

    async with env.analytics_db.analytics_session() as chk:
        r_a = await chk.get(AnalyticsMeta, "after_conn_norm")
        r_b = await chk.get(AnalyticsMeta, "after_conn_select")
        r_c = await chk.get(AnalyticsMeta, "after_conn_ac")
        assert r_a is not None and r_a.value == 31
        assert r_b is not None and r_b.value == 32
        assert r_c is not None and r_c.value == 33


async def test_acquire_run_unwinds_autocommit_session_owned_begin_and_nested_savepoints(
    env: JobTestEnv,
) -> None:
    """T-153 #4c part 2: AUTOCOMMIT session explicitly owning BEGIN IMMEDIATE + 3 nested savepoints unwinds cleanly before LOCK_SH."""
    import time as time_mod

    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.core.analytics_db import checkpoint_flock, resolve_ckpt_lock_path

    lock_path = resolve_ckpt_lock_path(db=env.analytics_db)
    assert lock_path is not None
    assert env.analytics_db._engine is not None
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    eng_ac = create_async_engine(
        f"sqlite+aiosqlite:///{env.analytics_path}",
        isolation_level="AUTOCOMMIT",
    )

    try:
        for label, use_conn_bind in (("ac_conn_sp3", True), ("ac_eng_sp3", False)):
            ex_acquired = asyncio.Event()
            writer_started = asyncio.Event()
            ex_write_ok = [False]

            async def _hold_ex_and_write(
                _label: str = label,
                _ex_acq: asyncio.Event = ex_acquired,
                _w_start: asyncio.Event = writer_started,
                _ok: list[bool] = ex_write_ok,
            ) -> None:
                async with checkpoint_flock(lock_path, shared=False):
                    _ex_acq.set()
                    await _w_start.wait()
                    async with env.analytics_db.analytics_session() as s2:
                        await s2.execute(text("BEGIN IMMEDIATE"))
                        await s2.execute(
                            text(
                                "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES (:k, 1)"
                            ),
                            {"k": f"ex_ok_{_label}"},
                        )
                        await s2.execute(text("COMMIT"))
                        _ok[0] = True

            ex_task = asyncio.create_task(_hold_ex_and_write())
            await ex_acquired.wait()
            t0 = time_mod.monotonic()

            if use_conn_bind:
                async with env.analytics_db._engine.connect() as conn_base:
                    conn_ac = await conn_base.execution_options(
                        isolation_level="AUTOCOMMIT"
                    )
                    sess = AsyncSession(bind=conn_ac)
                    await sess.execute(text("BEGIN IMMEDIATE"))
                    await sess.execute(
                        text("INSERT INTO analytics_meta (key, value) VALUES (:k, 1)"),
                        {"k": f"root_{label}"},
                    )
                    for idx in (1, 2, 3):
                        await sess.begin_nested()
                        await sess.execute(
                            text("INSERT INTO analytics_meta (key, value) VALUES (:k, :v)"),
                            {"k": f"sp{idx}_{label}", "v": idx + 1},
                        )
                    writer_started.set()
                    await asyncio.sleep(0.01)
                    acq_res = await acquire_run(
                        SESSION_T,
                        f"codes:{label}",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        session=sess,
                        deadline=time_mod.monotonic() + 2.0,
                    )
            else:
                async with AsyncSession(eng_ac) as sess:
                    await sess.execute(text("BEGIN IMMEDIATE"))
                    await sess.execute(
                        text("INSERT INTO analytics_meta (key, value) VALUES (:k, 1)"),
                        {"k": f"root_{label}"},
                    )
                    for idx in (1, 2, 3):
                        await sess.begin_nested()
                        await sess.execute(
                            text("INSERT INTO analytics_meta (key, value) VALUES (:k, :v)"),
                            {"k": f"sp{idx}_{label}", "v": idx + 1},
                        )
                    writer_started.set()
                    await asyncio.sleep(0.01)
                    acq_res = await acquire_run(
                        SESSION_T,
                        f"codes:{label}",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        session=sess,
                        deadline=time_mod.monotonic() + 2.0,
                    )

            await ex_task
            elapsed = time_mod.monotonic() - t0
            assert ex_write_ok[0] is True
            assert acq_res.outcome == "acquired"
            assert elapsed < 0.6

            async with env.analytics_db.analytics_session() as chk:
                assert await chk.get(AnalyticsMeta, f"ex_ok_{label}") is not None
                assert await chk.get(AnalyticsMeta, f"root_{label}") is None
                for idx in (1, 2, 3):
                    assert await chk.get(AnalyticsMeta, f"sp{idx}_{label}") is None
    finally:
        await eng_ac.dispose()


async def test_dialect_specific_sqlite_upsert_and_stateful_routing_rejected(
    tmp_path: Path,
) -> None:
    """T-156 #4a: dialect-specific sqlite_insert, update/delete, and stateful runtime routing splits all fail closed before writing."""
    import time as time_mod

    from sqlalchemy.dialects.sqlite.dml import Insert as SQLiteInsert
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session as SyncSession
    from sqlalchemy.sql.dml import Delete as CoreDelete
    from sqlalchemy.sql.dml import Update as CoreUpdate

    from app.core.analytics_db import checkpoint_flock, resolve_ckpt_lock_path
    from app.crud.daily_indicator import (
        expire_stale_runs,
        finish_run,
        record_non_session,
    )
    from app.models.analytics.daily_indicator import DailyIndicatorRun

    primary_db = tmp_path / "primary.db"
    rl_db = tmp_path / "rl.db"
    adb_a = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{tmp_path / 'dialect_a.db'}",
        primary_url=f"sqlite+aiosqlite:///{primary_db}",
        rate_limit_db_path=str(rl_db),
    )
    adb_b = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{tmp_path / 'dialect_b.db'}",
        primary_url=f"sqlite+aiosqlite:///{primary_db}",
        rate_limit_db_path=str(rl_db),
    )
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    try:
        assert await adb_a.init_analytics_db() is True
        assert await adb_b.init_analytics_db() is True
        assert adb_a._engine is not None and adb_b._engine is not None
        lock_a = resolve_ckpt_lock_path(db=adb_a)
        assert lock_a is not None
        eng_a_sync = adb_a._engine.sync_engine
        eng_b_sync = adb_b._engine.sync_engine

        # (a) Exact T-156 router: ONLY SQLite dialect Insert routes to B; generic Table.insert(),
        #     BEGIN IMMEDIATE, PRAGMA, and default all route to A.
        class _SQLiteUpsertOnlyToBSession(SyncSession):
            def get_bind(self, mapper=None, clause=None, **kw):
                if isinstance(clause, SQLiteInsert):
                    return eng_b_sync
                return eng_a_sync

        class _UpdateOnlyToBSession(SyncSession):
            def get_bind(self, mapper=None, clause=None, **kw):
                if isinstance(clause, CoreUpdate):
                    return eng_b_sync
                return eng_a_sync

        class _DeleteOnlyToBSession(SyncSession):
            def get_bind(self, mapper=None, clause=None, **kw):
                if isinstance(clause, CoreDelete):
                    return eng_b_sync
                return eng_a_sync

        # (c) Adversarial stateful router: passes EVERY pre-probe by returning A, and ONLY
        #     routes to B on the actual runtime ON CONFLICT DO UPDATE upsert statement!
        class _StatefulUpsertToBSession(SyncSession):
            def get_bind(self, mapper=None, clause=None, **kw):
                if isinstance(clause, SQLiteInsert) and getattr(
                    clause, "_post_values_clause", None
                ) is not None and getattr(
                    clause._post_values_clause, "update_values_to_set", None
                ):
                    return eng_b_sync
                return eng_a_sync

        # Hold LOCK_EX on lock_a to prove (a)/(b) fail closed BEFORE polling flock.
        async with checkpoint_flock(lock_a, shared=False):
            async with AsyncSession(
                sync_session_class=_SQLiteUpsertOnlyToBSession
            ) as sess_upsert:
                with pytest.raises(ValueError, match="mismatched session bindings"):
                    resolve_ckpt_lock_path(
                        db=adb_a,
                        session=sess_upsert,
                        mapper=DailyIndicatorRun,
                        clause=DailyIndicatorRun.__table__,
                    )
                t0 = time_mod.monotonic()
                with pytest.raises(ValueError, match="mismatched session bindings"):
                    await acquire_run(
                        SESSION_T,
                        "codes:dialect_upsert",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        db=adb_a,
                        session=sess_upsert,
                        deadline=time_mod.monotonic() + 1.5,
                    )
                assert time_mod.monotonic() - t0 < 0.8
                with pytest.raises(ValueError, match="mismatched session bindings"):
                    await record_non_session(
                        SESSION_T,
                        "codes:dialect_non_sess",
                        "cn",
                        t_now,
                        db=adb_a,
                        session=sess_upsert,
                    )

            for cls in (_UpdateOnlyToBSession, _DeleteOnlyToBSession):
                async with AsyncSession(sync_session_class=cls) as sess_dml:
                    with pytest.raises(ValueError, match="mismatched session bindings"):
                        await acquire_run(
                            SESSION_T,
                            "codes:dml_split",
                            "cn",
                            t_now,
                            win_end,
                            3600,
                            session=sess_dml,
                        )
                    with pytest.raises(ValueError, match="mismatched session bindings"):
                        await finish_run(1, "tok", t_now, session=sess_dml)
                    with pytest.raises(ValueError, match="mismatched session bindings"):
                        await expire_stale_runs(t_now, session=sess_dml)

        # (c) Stateful runtime router caught by _guard_session_get_bind before writing a single row to B!
        async with AsyncSession(sync_session_class=_StatefulUpsertToBSession) as sess_stateful:
            with pytest.raises(ValueError, match="mismatched bind"):
                await acquire_run(
                    SESSION_T,
                    "codes:stateful_split",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_stateful,
                )

        for mgr in (adb_a, adb_b):
            async with mgr.analytics_session() as chk:
                assert (
                    await chk.execute(text("SELECT COUNT(*) FROM daily_indicator_runs"))
                ).scalar_one() == 0
    finally:
        await adb_a.dispose_analytics_engine()
        await adb_b.dispose_analytics_engine()


async def test_acquire_run_rejects_unobserved_driver_tx_replacement_and_recovers_l1(
    env: JobTestEnv,
) -> None:
    """T-156 #4c + T-157 L1: unobserved driver ROLLBACK + BEGIN IMMEDIATE rejects with outer marker intact; stale EXTERNAL clears after raw ROLLBACK."""
    import time as time_mod

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.analytics_db import checkpoint_flock, resolve_ckpt_lock_path

    lock_path = resolve_ckpt_lock_path(db=env.analytics_db)
    assert lock_path is not None
    assert env.analytics_db._engine is not None
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    # Hold LOCK_EX across all replacement probes so any attempt to poll LOCK_SH fails slow.
    async with checkpoint_flock(lock_path, shared=False):
        # (a) Normal connection-bound session: SA INSERT -> unobserved driver ROLLBACK + BEGIN IMMEDIATE -> acquire_run.
        async with env.analytics_db._engine.connect() as conn_a:
            sess_a = AsyncSession(bind=conn_a)
            await sess_a.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('sa_orig_a', 1)")
            )
            drv_a = (await conn_a.get_raw_connection()).driver_connection
            await drv_a.execute("ROLLBACK")
            await drv_a.execute("BEGIN IMMEDIATE")
            await drv_a.execute(
                "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('rep_norm_conn', 41)"
            )
            t0 = time_mod.monotonic()
            with pytest.raises(RuntimeError, match="active external transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:rep_a",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_a,
                    deadline=time_mod.monotonic() + 1.5,
                )
            assert time_mod.monotonic() - t0 < 0.8
            await drv_a.execute("COMMIT")

        # (b) Normal engine-bound session + subsequent Session SQL (SELECT 1) after replacement.
        async with env.analytics_db.analytics_session() as sess_b:
            await sess_b.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('sa_orig_b', 2)")
            )
            conn_b = await sess_b.connection()
            drv_b = (await conn_b.get_raw_connection()).driver_connection
            await drv_b.execute("ROLLBACK")
            await drv_b.execute("BEGIN IMMEDIATE")
            await drv_b.execute(
                "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('rep_norm_eng_sql', 42)"
            )
            await sess_b.execute(text("SELECT 1"))
            t0 = time_mod.monotonic()
            with pytest.raises(RuntimeError, match="active external native transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:rep_b",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_b,
                    deadline=time_mod.monotonic() + 1.5,
                )
            assert time_mod.monotonic() - t0 < 0.8
            await drv_b.execute("COMMIT")

        # (c) AUTOCOMMIT connection-bound session: Session BEGIN IMMEDIATE -> unobserved driver
        #     ROLLBACK + BEGIN IMMEDIATE + subsequent Session SELECT 1 -> acquire_run.
        async with env.analytics_db._engine.connect() as conn_c_base:
            conn_c = await conn_c_base.execution_options(isolation_level="AUTOCOMMIT")
            sess_c = AsyncSession(bind=conn_c)
            await sess_c.execute(text("BEGIN IMMEDIATE"))
            await sess_c.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('sa_orig_c', 3)")
            )
            drv_c = (await conn_c.get_raw_connection()).driver_connection
            await drv_c.execute("ROLLBACK")
            await drv_c.execute("BEGIN IMMEDIATE")
            await drv_c.execute(
                "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('rep_ac_sql', 43)"
            )
            await sess_c.execute(text("SELECT 1"))
            t0 = time_mod.monotonic()
            with pytest.raises(RuntimeError, match="active external transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:rep_c",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_c,
                    deadline=time_mod.monotonic() + 1.5,
                )
            assert time_mod.monotonic() - t0 < 0.8
            await drv_c.execute("COMMIT")

    # Verify all 3 outer replacement markers persisted and none of the discarded SA originals did.
    async with env.analytics_db.analytics_session() as chk:
        r1 = await chk.get(AnalyticsMeta, "rep_norm_conn")
        r2 = await chk.get(AnalyticsMeta, "rep_norm_eng_sql")
        r3 = await chk.get(AnalyticsMeta, "rep_ac_sql")
        assert r1 is not None and r1.value == 41
        assert r2 is not None and r2.value == 42
        assert r3 is not None and r3.value == 43
        assert await chk.get(AnalyticsMeta, "sa_orig_a") is None
        assert await chk.get(AnalyticsMeta, "sa_orig_b") is None
        assert await chk.get(AnalyticsMeta, "sa_orig_c") is None

    # (d) T-157 L1 recovery: raw BEGIN -> SA SELECT (sets EXTERNAL) -> raw ROLLBACK -> SA INSERT
    #     must clear stale EXTERNAL and unwind cleanly into acquired!
    async with env.analytics_db._engine.connect() as conn_l1:
        drv_l1 = (await conn_l1.get_raw_connection()).driver_connection
        await drv_l1.execute("BEGIN IMMEDIATE")
        sess_l1 = AsyncSession(bind=conn_l1)
        await sess_l1.execute(text("SELECT 1"))
        await drv_l1.execute("ROLLBACK")
        await sess_l1.execute(
            text("INSERT INTO analytics_meta (key, value) VALUES ('l1_sa_clean', 44)")
        )
        res_l1 = await acquire_run(
            SESSION_T,
            "codes:l1_recovery",
            "cn",
            t_now,
            win_end,
            3600,
            session=sess_l1,
            deadline=time_mod.monotonic() + 2.0,
        )
        assert res_l1.outcome == "acquired"
    async with env.analytics_db.analytics_session() as chk_l1:
        assert await chk_l1.get(AnalyticsMeta, "l1_sa_clean") is None


async def test_unbound_stateful_router_switching_a_to_b_enforces_single_identity(
    tmp_path: Path,
) -> None:
    """T-159 #4a: unbound stateful router switching A -> B after single resolution is blocked by the same locked identity (zero writes)."""
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session as SyncSession

    from app.crud.daily_indicator import finish_run, record_non_session

    primary_db = tmp_path / "primary.db"
    rl_db = tmp_path / "rl.db"
    adb_a = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{tmp_path / 'single_a.db'}",
        primary_url=f"sqlite+aiosqlite:///{primary_db}",
        rate_limit_db_path=str(rl_db),
    )
    adb_b = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{tmp_path / 'single_b.db'}",
        primary_url=f"sqlite+aiosqlite:///{primary_db}",
        rate_limit_db_path=str(rl_db),
    )
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    try:
        assert await adb_a.init_analytics_db() is True
        assert await adb_b.init_analytics_db() is True
        assert adb_a._engine is not None and adb_b._engine is not None
        eng_a_sync = adb_a._engine.sync_engine
        eng_b_sync = adb_b._engine.sync_engine

        # Stateful router that returns A during the entire initial probe pass
        # (until the final default() probe of resolve_ckpt_lock_identity completes),
        # then switches permanently to B for every subsequent get_bind() call!
        def _make_switch_session_cls() -> type[SyncSession]:
            switched = [False]
            default_seen = [0]

            class _SwitchAfterResolutionSession(SyncSession):
                def get_bind(self, mapper=None, clause=None, **kw):
                    if switched[0]:
                        return eng_b_sync
                    if mapper is None and clause is None:
                        default_seen[0] += 1
                        # _extract_session_bind probes sync_sess.get_bind() then session.get_bind()
                        if default_seen[0] >= 2:
                            switched[0] = True
                    return eng_a_sync

            return _SwitchAfterResolutionSession

        # acquire_run locks A and pins the runtime guard to that SAME single resolution (A),
        # so switching to B on the first SQL execution raises ValueError and writes zero rows.
        async with AsyncSession(sync_session_class=_make_switch_session_cls()) as sess_acq:
            with pytest.raises(ValueError, match="mismatched bind"):
                await acquire_run(
                    SESSION_T,
                    "codes:switch_acq",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_acq,
                )

        async with AsyncSession(sync_session_class=_make_switch_session_cls()) as sess_ns:
            with pytest.raises(ValueError, match="mismatched bind"):
                await record_non_session(
                    SESSION_T,
                    "codes:switch_ns",
                    "cn",
                    t_now,
                    session=sess_ns,
                )

        async with AsyncSession(sync_session_class=_make_switch_session_cls()) as sess_fin:
            with pytest.raises(ValueError, match="mismatched bind"):
                await finish_run(1, "tok", t_now, session=sess_fin)

        for mgr in (adb_a, adb_b):
            async with mgr.analytics_session() as chk:
                assert (
                    await chk.execute(text("SELECT COUNT(*) FROM daily_indicator_runs"))
                ).scalar_one() == 0
    finally:
        await adb_a.dispose_analytics_engine()
        await adb_b.dispose_analytics_engine()


async def test_acquire_run_rejects_replacement_tx_after_sa_savepoint_release_rollback_to_and_failed_release(
    env: JobTestEnv,
) -> None:
    """T-159 #4c: raw ROLLBACK + replacement BEGIN IMMEDIATE followed by SA SAVEPOINT / RELEASE / ROLLBACK TO / failed RELEASE rejects before rollback/LOCK_SH with outer marker intact."""
    import time as time_mod

    from sqlalchemy.exc import OperationalError as SAOperationalError
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.analytics_db import checkpoint_flock, resolve_ckpt_lock_path

    lock_path = resolve_ckpt_lock_path(db=env.analytics_db)
    assert lock_path is not None
    assert env.analytics_db._engine is not None
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    cases = [
        ("rep_sa_release", [("SAVEPOINT u1", False), ("RELEASE SAVEPOINT u1", False)], 51),
        ("rep_sa_rbto", [("SAVEPOINT u2", False), ("ROLLBACK TO SAVEPOINT u2", False)], 52),
        ("rep_sa_failed_release", [("RELEASE SAVEPOINT does_not_exist", True)], 53),
    ]

    async with checkpoint_flock(lock_path, shared=False):
        for key, statements, marker_val in cases:
            async with env.analytics_db._engine.connect() as conn:
                sess = AsyncSession(bind=conn)
                await sess.execute(
                    text("INSERT INTO analytics_meta (key, value) VALUES (:k, 1)"),
                    {"k": f"orig_{key}"},
                )
                drv = (await conn.get_raw_connection()).driver_connection
                await drv.execute("ROLLBACK")
                await drv.execute("BEGIN IMMEDIATE")
                await drv.execute(
                    "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES (?, ?)",
                    (key, marker_val),
                )
                for stmt_sql, expect_err in statements:
                    if expect_err:
                        with pytest.raises(SAOperationalError):
                            await sess.execute(text(stmt_sql))
                    else:
                        await sess.execute(text(stmt_sql))

                t0 = time_mod.monotonic()
                with pytest.raises(RuntimeError, match="active external transaction"):
                    await acquire_run(
                        SESSION_T,
                        f"codes:{key}",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        session=sess,
                        deadline=time_mod.monotonic() + 1.5,
                    )
                assert time_mod.monotonic() - t0 < 0.8
                await drv.execute("COMMIT")

    async with env.analytics_db.analytics_session() as chk:
        for key, _, marker_val in cases:
            row = await chk.get(AnalyticsMeta, key)
            assert row is not None and row.value == marker_val
            assert await chk.get(AnalyticsMeta, f"orig_{key}") is None


async def test_primary_sqlite_engine_preserves_comment_prefixed_savepoints(
    tmp_path: Path,
) -> None:
    """T-159 #4c primary DB: comment-prefixed SAVEPOINT keep followed by plain SAVEPOINT + ROLLBACK TO keep is preserved."""
    from sqlalchemy.ext.asyncio import create_async_engine

    primary_eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'primary_sp.db'}")
    try:
        async with primary_eng.begin() as conn:
            await conn.execute(text("CREATE TABLE items (k TEXT PRIMARY KEY, v INT)"))

        # (a) Comment-prefixed SAVEPOINT keep after DML, then plain SAVEPOINT + ROLLBACK TO keep.
        async with primary_eng.begin() as conn:
            await conn.execute(text("INSERT INTO items VALUES ('kept_before', 1)"))
            await conn.execute(text("/* test comment */ SAVEPOINT keep"))
            await conn.execute(text("INSERT INTO items VALUES ('rolled_in_keep', 2)"))
            await conn.execute(text("SAVEPOINT inner_plain"))
            await conn.execute(text("INSERT INTO items VALUES ('rolled_in_inner', 3)"))
            await conn.execute(text("ROLLBACK TO SAVEPOINT keep"))
            await conn.execute(text("RELEASE SAVEPOINT keep"))

        # (b) Comment-prefixed SAVEPOINT as the very first statement of a transaction.
        async with primary_eng.begin() as conn:
            await conn.execute(text("/* leading */ SAVEPOINT keep_first"))
            await conn.execute(text("INSERT INTO items VALUES ('rolled_first', 4)"))
            await conn.execute(text("SAVEPOINT inner_first"))
            await conn.execute(text("ROLLBACK TO SAVEPOINT keep_first"))
            await conn.execute(text("RELEASE SAVEPOINT keep_first"))

        async with primary_eng.connect() as chk:
            rows = sorted((await chk.execute(text("SELECT k, v FROM items"))).all())
            assert rows == [("kept_before", 1)]
    finally:
        await primary_eng.dispose()


async def test_acquire_run_atomic_proof_clean_under_cancellation_and_sqlite_auth_faults(
    env: JobTestEnv,
) -> None:
    """T-162 #4c: cancellation or SQLITE_AUTH during ownership verification never leaves broken savepoints or an active writer."""
    import sqlite3
    import time as time_mod

    from app.core.analytics_db import sync_conn_raw_sqlite_in_tx

    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    # (a) asyncio.CancelledError arriving right after the atomic worker callback completes:
    #     SQLite is ALREADY rolled back (no active writer / pending write) and AsyncSession.close()
    #     succeeds without `no such savepoint: sa_savepoint_2`.
    async with env.analytics_db.analytics_session() as sess_cancel:
        await sess_cancel.execute(
            text("INSERT INTO analytics_meta (key, value) VALUES ('cancel_root', 1)")
        )
        await sess_cancel.begin_nested()
        await sess_cancel.execute(
            text("INSERT INTO analytics_meta (key, value) VALUES ('cancel_sp1', 2)")
        )
        await sess_cancel.begin_nested()
        await sess_cancel.execute(
            text("INSERT INTO analytics_meta (key, value) VALUES ('cancel_sp2', 3)")
        )
        conn_c = await sess_cancel.connection()
        sc_c = conn_c.sync_connection
        drv_c = (await conn_c.get_raw_connection()).driver_connection
        orig_execute = drv_c._execute

        async def _cancel_immediately_after_worker(fn):
            await orig_execute(fn)
            raise asyncio.CancelledError

        drv_c._execute = _cancel_immediately_after_worker
        try:
            with pytest.raises(asyncio.CancelledError):
                await acquire_run(
                    SESSION_T,
                    "codes:cancel_proof",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_cancel,
                    deadline=time_mod.monotonic() + 2.0,
                )
        finally:
            drv_c._execute = orig_execute

        # Native SQLite writer is already gone BEFORE AsyncSession.close() runs!
        assert sync_conn_raw_sqlite_in_tx(sc_c) is False
        async with env.analytics_db.analytics_session() as peer:
            await peer.execute(text("BEGIN IMMEDIATE"))
            await peer.execute(
                text(
                    "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('peer_unblocked', 1)"
                )
            )
            await peer.execute(text("COMMIT"))

    # (b) SQLITE_AUTH denying SAVEPOINT creation (reseed fault): because proof+rollback does
    #     zero savepoint re-seeding, acquire_run unwinds and succeeds cleanly and close() is clean.
    async with env.analytics_db.analytics_session() as sess_reseed:
        await sess_reseed.execute(
            text("INSERT INTO analytics_meta (key, value) VALUES ('auth_reseed_r', 1)")
        )
        await sess_reseed.begin_nested()
        await sess_reseed.execute(
            text("INSERT INTO analytics_meta (key, value) VALUES ('auth_reseed_sp1', 2)")
        )
        await sess_reseed.begin_nested()
        await sess_reseed.execute(
            text("INSERT INTO analytics_meta (key, value) VALUES ('auth_reseed_sp2', 3)")
        )
        conn_r = await sess_reseed.connection()
        drv_r = (await conn_r.get_raw_connection()).driver_connection

        def _deny_new_savepoint(action, arg1, arg2, dbname, source):
            if action == sqlite3.SQLITE_SAVEPOINT and arg1 == "BEGIN":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        await drv_r.set_authorizer(_deny_new_savepoint)
        try:
            res_reseed = await acquire_run(
                SESSION_T,
                "codes:auth_reseed_ok",
                "cn",
                t_now,
                win_end,
                3600,
                session=sess_reseed,
                deadline=time_mod.monotonic() + 2.0,
            )
            assert res_reseed.outcome == "acquired"
        finally:
            await drv_r.set_authorizer(None)

    # (c) SQLITE_AUTH denying RELEASE or ROLLBACK: fails closed BEFORE popping any caller
    #     savepoints so AsyncSession.close() rolls back cleanly with zero errors.
    for label, deny_action in (
        ("deny_release", sqlite3.SQLITE_SAVEPOINT),
        ("deny_rollback", sqlite3.SQLITE_TRANSACTION),
    ):
        async with env.analytics_db.analytics_session() as sess_deny:
            await sess_deny.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES (:k, 1)"),
                {"k": f"{label}_r"},
            )
            await sess_deny.begin_nested()
            await sess_deny.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES (:k, 2)"),
                {"k": f"{label}_sp1"},
            )
            await sess_deny.begin_nested()
            await sess_deny.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES (:k, 3)"),
                {"k": f"{label}_sp2"},
            )
            conn_d = await sess_deny.connection()
            drv_d = (await conn_d.get_raw_connection()).driver_connection

            def _deny(action, arg1, arg2, dbname, source, _target=deny_action):
                if action == _target:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            await drv_d.set_authorizer(_deny)
            try:
                with pytest.raises(RuntimeError, match="active external native transaction"):
                    await acquire_run(
                        SESSION_T,
                        f"codes:{label}",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        session=sess_deny,
                        deadline=time_mod.monotonic() + 2.0,
                    )
            finally:
                await drv_d.set_authorizer(None)
            # Exiting context calls AsyncSession.close() -> rolls back sa_savepoint_2, sa_savepoint_1, root cleanly!

    async with env.analytics_db.analytics_session() as chk:
        assert await chk.get(AnalyticsMeta, "peer_unblocked") is not None
        for leaked_key in (
            "cancel_root",
            "cancel_sp1",
            "cancel_sp2",
            "auth_reseed_r",
            "auth_reseed_sp1",
            "auth_reseed_sp2",
            "deny_release_r",
            "deny_release_sp1",
            "deny_release_sp2",
            "deny_rollback_r",
            "deny_rollback_sp1",
            "deny_rollback_sp2",
        ):
            assert await chk.get(AnalyticsMeta, leaked_key) is None


async def test_acquire_run_unwinds_first_statement_begin_nested_after_savepoint_rollback(
    env: JobTestEnv,
) -> None:
    """T-163 L1: begin_nested() as first statement + sp.rollback() preserves ownership marker and unwinds cleanly."""
    import time as time_mod

    from sqlalchemy.ext.asyncio import AsyncSession

    assert env.analytics_db._engine is not None
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    # Engine-bound session: first statement is begin_nested(), then sp1.rollback(), then acquire_run.
    async with env.analytics_db.analytics_session() as sess_eng:
        sp1 = await sess_eng.begin_nested()
        await sess_eng.execute(
            text("INSERT INTO analytics_meta (key, value) VALUES ('l1_first_eng', 1)")
        )
        await sp1.rollback()
        res_eng = await acquire_run(
            SESSION_T,
            "codes:l1_first_nested_eng",
            "cn",
            t_now,
            win_end,
            3600,
            session=sess_eng,
            deadline=time_mod.monotonic() + 2.0,
        )
        assert res_eng.outcome == "acquired"

    # Connection-bound session: first statement is begin_nested(), then sp1.rollback(), then acquire_run.
    async with env.analytics_db._engine.connect() as conn:
        sess_conn = AsyncSession(bind=conn)
        sp2 = await sess_conn.begin_nested()
        await sess_conn.execute(
            text("INSERT INTO analytics_meta (key, value) VALUES ('l1_first_conn', 2)")
        )
        await sp2.rollback()
        res_conn = await acquire_run(
            SESSION_T,
            "codes:l1_first_nested_conn",
            "cn",
            t_now,
            win_end,
            3600,
            session=sess_conn,
            deadline=time_mod.monotonic() + 2.0,
        )
        assert res_conn.outcome == "acquired"

    async with env.analytics_db.analytics_session() as chk:
        assert await chk.get(AnalyticsMeta, "l1_first_eng") is None
        assert await chk.get(AnalyticsMeta, "l1_first_conn") is None


async def test_acquire_run_rolls_back_pending_nested_first_writes_never_commits(
    env: JobTestEnv,
    tmp_path: Path,
) -> None:
    """T-166 HIGH-1 + LOW-3 + T-165 L1/L2: pending nested-first writes (engine/conn, normal/AUTOCOMMIT, outer DML, multi-conn L2) are ROLLED BACK, never committed."""
    import time as time_mod

    from sqlalchemy import Column, Integer, MetaData, String, Table
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    assert env.analytics_db._engine is not None
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    eng_ac = create_async_engine(
        f"sqlite+aiosqlite:///{env.analytics_path}",
        isolation_level="AUTOCOMMIT",
    )
    aux_adb = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{tmp_path / 'aux_l2.db'}",
        primary_url=f"sqlite+aiosqlite:///{env.primary_path}",
        rate_limit_db_path=str(env.rl_path),
    )

    try:
        # 1. Engine-bound normal: pending nested-first INSERT (NOT rolled back by caller) -> acquire_run rolls back!
        async with env.analytics_db.analytics_session() as s1:
            await s1.begin_nested()
            await s1.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('nf_eng_norm', 1)")
            )
            r1 = await acquire_run(
                SESSION_T, "codes:nf_eng_norm", "cn", t_now, win_end, 3600,
                session=s1, deadline=time_mod.monotonic() + 2.0,
            )
            assert r1.outcome == "acquired"

        # 2. Connection-bound normal: pending nested-first INSERT -> rolled back!
        async with env.analytics_db._engine.connect() as c2:
            s2 = AsyncSession(bind=c2)
            await s2.begin_nested()
            await s2.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('nf_conn_norm', 2)")
            )
            r2 = await acquire_run(
                SESSION_T, "codes:nf_conn_norm", "cn", t_now, win_end, 3600,
                session=s2, deadline=time_mod.monotonic() + 2.0,
            )
            assert r2.outcome == "acquired"

        # 3. Engine-bound AUTOCOMMIT: pending nested-first INSERT -> rolled back!
        async with AsyncSession(eng_ac) as s3:
            await s3.begin_nested()
            await s3.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('nf_eng_ac', 3)")
            )
            r3 = await acquire_run(
                SESSION_T, "codes:nf_eng_ac", "cn", t_now, win_end, 3600,
                session=s3, deadline=time_mod.monotonic() + 2.0,
            )
            assert r3.outcome == "acquired"

        # 4. Connection-bound AUTOCOMMIT: pending nested-first INSERT -> rolled back!
        async with env.analytics_db._engine.connect() as c4_base:
            c4 = await c4_base.execution_options(isolation_level="AUTOCOMMIT")
            s4 = AsyncSession(bind=c4)
            await s4.begin_nested()
            await s4.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('nf_conn_ac', 4)")
            )
            r4 = await acquire_run(
                SESSION_T, "codes:nf_conn_ac", "cn", t_now, win_end, 3600,
                session=s4, deadline=time_mod.monotonic() + 2.0,
            )
            assert r4.outcome == "acquired"

        # 5. Nested-first + sp.rollback() + outer root INSERT -> outer INSERT rolled back!
        async with env.analytics_db.analytics_session() as s5:
            sp5 = await s5.begin_nested()
            await s5.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('nf_rb_inner', 5)")
            )
            await sp5.rollback()
            await s5.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('nf_rb_outer', 6)")
            )
            r5 = await acquire_run(
                SESSION_T, "codes:nf_rb_outer", "cn", t_now, win_end, 3600,
                session=s5, deadline=time_mod.monotonic() + 2.0,
            )
            assert r5.outcome == "acquired"

        # 6. Multi-connection L2: nested-first pending INSERT on analytics conn1 + raw driver
        #    replacement on aux conn2 -> acquire_run rejects with RuntimeError, conn1 MUST NOT
        #    commit (0 rows!), and conn2's replacement marker stays intact!
        assert await aux_adb.init_analytics_db() is True
        assert aux_adb._engine is not None
        aux_meta = MetaData()
        aux_tbl = Table(
            "aux_items", aux_meta,
            Column("k", String, primary_key=True),
            Column("v", Integer),
        )
        async with aux_adb._engine.begin() as ac:
            await ac.run_sync(aux_meta.create_all)

        async with AsyncSession(
            bind=env.analytics_db._engine,
            binds={aux_tbl: aux_adb._engine},
        ) as s_multi:
            # conn1 (analytics DB): nested-first pending write
            await s_multi.begin_nested()
            await s_multi.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('l2_nf_conn1', 7)")
            )
            # conn2 (aux DB): SA write then unobserved driver replacement
            await s_multi.execute(aux_tbl.insert().values(k="aux_sa", v=1))
            aux_conn = await s_multi.connection(bind_arguments={"clause": aux_tbl})
            aux_drv = (await aux_conn.get_raw_connection()).driver_connection
            await aux_drv.execute("ROLLBACK")
            await aux_drv.execute("BEGIN IMMEDIATE")
            await aux_drv.execute("INSERT INTO aux_items (k, v) VALUES ('aux_rep', 99)")

            with pytest.raises(RuntimeError, match="active external native transaction"):
                await acquire_run(
                    SESSION_T, "codes:l2_multi_nf", "cn", t_now, win_end, 3600,
                    session=s_multi, deadline=time_mod.monotonic() + 2.0,
                )
            await aux_drv.execute("COMMIT")
            # Test manually ran raw ROLLBACK+COMMIT on aux_conn behind SA's nested savepoint;
            # invalidate aux_conn before s_multi.__aexit__ closes it.
            await aux_conn.invalidate()

        async with env.analytics_db.analytics_session() as chk:
            for k in (
                "nf_eng_norm",
                "nf_conn_norm",
                "nf_eng_ac",
                "nf_conn_ac",
                "nf_rb_inner",
                "nf_rb_outer",
                "l2_nf_conn1",
            ):
                assert await chk.get(AnalyticsMeta, k) is None, f"unintended durable write: {k}"

        async with aux_adb._engine.connect() as chk_aux:
            aux_rows = sorted((await chk_aux.execute(text("SELECT k, v FROM aux_items"))).all())
            assert aux_rows == [("aux_rep", 99)]
    finally:
        await eng_ac.dispose()
        await aux_adb.dispose_analytics_engine()


async def test_acquire_run_faulty_rollback_authorizer_and_mid_worker_cancellation(
    env: JobTestEnv,
    tmp_path: Path,
) -> None:
    """T-165 #4c: stateful EXPLAIN-ok/ROLLBACK-deny authorizer and mid-worker CancelledError both leave zero leaked pool slots, zero active writers, and clean AsyncSession.close()."""
    import sqlite3
    import threading
    import time as time_mod
    from contextlib import suppress

    one_slot_adb = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{tmp_path / 'fault_1slot.db'}",
        primary_url=f"sqlite+aiosqlite:///{env.primary_path}",
        rate_limit_db_path=str(env.rl_path),
        pool_size=1,
        max_overflow=0,
    )
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    try:
        assert await one_slot_adb.init_analytics_db() is True
        assert one_slot_adb._engine is not None

        # (a) Bug 3b: authorizer allows EXPLAIN ROLLBACK (1st SQLITE_TRANSACTION) and
        #     ROLLBACK TO SAVEPOINT, then denies actual ROLLBACK (2nd SQLITE_TRANSACTION).
        async with one_slot_adb.analytics_session() as sess_auth:
            await sess_auth.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('b3b_root', 1)")
            )
            await sess_auth.begin_nested()
            await sess_auth.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('b3b_sp1', 2)")
            )
            await sess_auth.begin_nested()
            await sess_auth.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('b3b_sp2', 3)")
            )
            conn_a = await sess_auth.connection()
            drv_a = (await conn_a.get_raw_connection()).driver_connection
            rb_auth_hits = [0]

            def _allow_explain_deny_actual_rollback(action, arg1, arg2, db, src):
                if action == sqlite3.SQLITE_TRANSACTION and arg1 == "ROLLBACK":
                    rb_auth_hits[0] += 1
                    if rb_auth_hits[0] >= 2:
                        return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            await drv_a.set_authorizer(_allow_explain_deny_actual_rollback)
            with pytest.raises(RuntimeError, match="active external native transaction"):
                await acquire_run(
                    SESSION_T,
                    "codes:b3b_stateful_auth",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess_auth,
                    deadline=time_mod.monotonic() + 2.0,
                )
        # Exiting `async with` ran AsyncSession.close() cleanly AND returned the sole pool slot!
        assert one_slot_adb._engine.sync_engine.pool.checkedout() == 0

        # (b) Bug 3a: asyncio.CancelledError fires while the aiosqlite worker is mid-ROLLBACK
        #     (right inside the 2nd SQLITE_TRANSACTION authorizer callback).
        loop = asyncio.get_running_loop()
        task_ref: list[asyncio.Task[object]] = []

        async def _run_mid_worker_cancel() -> None:
            async with one_slot_adb.analytics_session() as sess_c:
                await sess_c.execute(
                    text("INSERT INTO analytics_meta (key, value) VALUES ('b3a_root', 1)")
                )
                await sess_c.begin_nested()
                await sess_c.execute(
                    text("INSERT INTO analytics_meta (key, value) VALUES ('b3a_sp1', 2)")
                )
                await sess_c.begin_nested()
                await sess_c.execute(
                    text("INSERT INTO analytics_meta (key, value) VALUES ('b3a_sp2', 3)")
                )
                conn_c = await sess_c.connection()
                drv_c = (await conn_c.get_raw_connection()).driver_connection
                hits = [0]

                def _cancel_mid_real_rollback(action, arg1, arg2, db, src):
                    if action == sqlite3.SQLITE_TRANSACTION and arg1 == "ROLLBACK":
                        hits[0] += 1
                        if hits[0] >= 2:
                            loop.call_soon_threadsafe(task_ref[0].cancel)
                            threading.Event().wait(0.03)
                    return sqlite3.SQLITE_OK

                await drv_c.set_authorizer(_cancel_mid_real_rollback)
                try:
                    await acquire_run(
                        SESSION_T,
                        "codes:b3a_mid_worker_cancel",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        session=sess_c,
                        deadline=time_mod.monotonic() + 2.0,
                    )
                finally:
                    with suppress(Exception):
                        await drv_c.set_authorizer(None)

        cancel_task = asyncio.create_task(_run_mid_worker_cancel())
        task_ref.append(cancel_task)
        with pytest.raises(asyncio.CancelledError):
            await cancel_task

        # Pool slot returned cleanly AND no active SQLite writer or pending writes remain!
        assert one_slot_adb._engine.sync_engine.pool.checkedout() == 0
        async with one_slot_adb.analytics_session() as verify_s:
            await verify_s.execute(text("BEGIN IMMEDIATE"))
            await verify_s.execute(
                text(
                    "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('after_faults_ok', 1)"
                )
            )
            await verify_s.execute(text("COMMIT"))
        async with one_slot_adb.analytics_session() as chk:
            assert await chk.get(AnalyticsMeta, "after_faults_ok") is not None
            for k in ("b3b_root", "b3b_sp1", "b3b_sp2", "b3a_root", "b3a_sp1", "b3a_sp2"):
                assert await chk.get(AnalyticsMeta, k) is None
    finally:
        await one_slot_adb.dispose_analytics_engine()


async def test_primary_db_engine_has_zero_analytics_hooks_and_exact_nested_first_parity(
    tmp_path: Path,
) -> None:
    """T-166 MEDIUM-2 & LOW-4: primary-style SQLite engines emit zero _bm_sa_own markers and match stock SQLite nested-first semantics."""
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    primary_eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'primary_parity.db'}")
    traced_sql: list[str] = []
    try:
        async with primary_eng.begin() as conn:
            await conn.execute(text("CREATE TABLE pri_t (k TEXT PRIMARY KEY, v INT)"))

        async with primary_eng.connect() as trace_c:
            drv = (await trace_c.get_raw_connection()).driver_connection
            await drv.set_trace_callback(traced_sql.append)
            await trace_c.close()

        # Run 30 mixed nested-first sessions (matching primary DB idioms in group/instrument/sector_sync):
        # - sp.commit() + outer rollback (nested-first committed work stays durable in stock pysqlite)
        # - sp.commit() + outer commit
        # - IntegrityError inside begin_nested() -> rollback_to + outer commit
        for i in range(30):
            async with AsyncSession(primary_eng) as s:
                sp = await s.begin_nested()
                await s.execute(
                    text("INSERT INTO pri_t VALUES (:k, :v)"),
                    {"k": f"k_{i}", "v": i},
                )
                await sp.commit()
                if i % 3 == 0:
                    await s.rollback()
                elif i % 3 == 1:
                    with pytest.raises(IntegrityError):
                        async with s.begin_nested():
                            await s.execute(
                                text("INSERT INTO pri_t VALUES (:k, :v)"),
                                {"k": f"k_{i}", "v": 999},
                            )
                    await s.commit()
                else:
                    await s.commit()

        assert not any("_bm_sa_own" in q for q in traced_sql), f"leaked analytics marker on primary DB: {traced_sql}"
        async with primary_eng.connect() as chk:
            rows = sorted((await chk.execute(text("SELECT k, v FROM pri_t"))).all())
            # All 30 nested-first committed rows survived (including the 10 where outer rolled back)!
            assert len(rows) == 30
            assert rows == sorted((f"k_{i}", i) for i in range(30))
    finally:
        await primary_eng.dispose()


async def test_acquire_run_cancellation_during_fault_invalidation_preserves_cancelled_error(
    env: JobTestEnv,
    tmp_path: Path,
) -> None:
    """T-168: CancelledError arriving during sync_conn.invalidate() after native ROLLBACK denial propagates CancelledError (not RuntimeError) with clean close and 0 pool leak."""
    import sqlite3
    import time as time_mod

    one_slot_adb = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{tmp_path / 'cancel_inv_1slot.db'}",
        primary_url=f"sqlite+aiosqlite:///{env.primary_path}",
        rate_limit_db_path=str(env.rl_path),
        pool_size=1,
        max_overflow=0,
    )
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    try:
        assert await one_slot_adb.init_analytics_db() is True
        assert one_slot_adb._engine is not None
        task_ref: list[asyncio.Task[object]] = []

        async def _run_cancel_during_invalidate() -> None:
            async with one_slot_adb.analytics_session() as sess:
                await sess.execute(
                    text("INSERT INTO analytics_meta (key, value) VALUES ('inv_root', 1)")
                )
                await sess.begin_nested()
                await sess.execute(
                    text("INSERT INTO analytics_meta (key, value) VALUES ('inv_sp1', 2)")
                )
                await sess.begin_nested()
                await sess.execute(
                    text("INSERT INTO analytics_meta (key, value) VALUES ('inv_sp2', 3)")
                )
                conn = await sess.connection()
                sc = conn.sync_connection
                drv = (await conn.get_raw_connection()).driver_connection
                rb_hits = [0]

                def _allow_explain_deny_real_rollback(action, arg1, arg2, db, src):
                    if action == sqlite3.SQLITE_TRANSACTION and arg1 == "ROLLBACK":
                        rb_hits[0] += 1
                        if rb_hits[0] >= 2:
                            return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                await drv.set_authorizer(_allow_explain_deny_real_rollback)

                # Cancel the outer task RIGHT inside sync_conn.invalidate() so CancelledError
                # hits the invalidation shield loop after closed_on_fault=True!
                orig_invalidate = sc.invalidate

                def _invalidate_and_cancel(*args, **kwargs):
                    task_ref[0].cancel()
                    return orig_invalidate(*args, **kwargs)

                sc.invalidate = _invalidate_and_cancel  # type: ignore[method-assign]
                await acquire_run(
                    SESSION_T,
                    "codes:cancel_during_inv",
                    "cn",
                    t_now,
                    win_end,
                    3600,
                    session=sess,
                    deadline=time_mod.monotonic() + 2.0,
                )

        task = asyncio.create_task(_run_cancel_during_invalidate())
        task_ref.append(task)
        with pytest.raises(asyncio.CancelledError):
            await task

        # Zero checked-out pool slots, zero active writer, zero pending writes!
        assert one_slot_adb._engine.sync_engine.pool.checkedout() == 0
        async with one_slot_adb.analytics_session() as peer:
            await peer.execute(text("BEGIN IMMEDIATE"))
            await peer.execute(
                text(
                    "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('post_cancel_inv_ok', 1)"
                )
            )
            await peer.execute(text("COMMIT"))
        async with one_slot_adb.analytics_session() as chk:
            assert await chk.get(AnalyticsMeta, "post_cancel_inv_ok") is not None
            for k in ("inv_root", "inv_sp1", "inv_sp2"):
                assert await chk.get(AnalyticsMeta, k) is None
    finally:
        await one_slot_adb.dispose_analytics_engine()


async def test_tracked_engine_negative_cache_clears_on_dynamic_registration(
    tmp_path: Path,
) -> None:
    """T-169 L1 + T-172 L2: untracked engines cache False, dynamic registration clears it, and global state is restored."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core.analytics_db import (
        _ANALYTICS_DB_REALPATHS,
        _EXPLICIT_TRACKED_ENGINES,
        _TRACKED_ENGINE_CACHE,
        SA_OWNS_NATIVE_TX_INFO_KEY,
        register_analytics_tx_tracking,
    )

    p1 = tmp_path / "dyn_path.db"
    p2 = tmp_path / "dyn_eng.db"
    eng1 = create_async_engine(f"sqlite+aiosqlite:///{p1}")
    eng2 = create_async_engine(f"sqlite+aiosqlite:///{p2}")
    saved_realpaths = set(_ANALYTICS_DB_REALPATHS)

    try:
        for eng in (eng1, eng2):
            async with eng.begin() as c:
                await c.execute(text("CREATE TABLE t (x INT)"))
                assert c.sync_connection.info.get(SA_OWNS_NATIVE_TX_INFO_KEY) is None
            assert _TRACKED_ENGINE_CACHE.get(eng.sync_engine) is False

        # Dynamic path registration clears negative cache -> eng1 immediately starts tracking.
        register_analytics_tx_tracking(p1)
        async with eng1.begin() as c1:
            await c1.execute(text("INSERT INTO t VALUES (1)"))
            assert c1.sync_connection.info.get(SA_OWNS_NATIVE_TX_INFO_KEY) is True
        assert _TRACKED_ENGINE_CACHE.get(eng1.sync_engine) is True

        # eng2 was still untracked -> negative-cached False again, then direct engine registration enables tracking.
        async with eng2.begin() as c2_pre:
            await c2_pre.execute(text("INSERT INTO t VALUES (1)"))
            assert c2_pre.sync_connection.info.get(SA_OWNS_NATIVE_TX_INFO_KEY) is None
        assert _TRACKED_ENGINE_CACHE.get(eng2.sync_engine) is False

        register_analytics_tx_tracking(eng2)
        async with eng2.begin() as c2_post:
            await c2_post.execute(text("INSERT INTO t VALUES (2)"))
            assert c2_post.sync_connection.info.get(SA_OWNS_NATIVE_TX_INFO_KEY) is True
        assert eng2.sync_engine in _EXPLICIT_TRACKED_ENGINES
    finally:
        _EXPLICIT_TRACKED_ENGINES.discard(eng1.sync_engine)
        _EXPLICIT_TRACKED_ENGINES.discard(eng2.sync_engine)
        _ANALYTICS_DB_REALPATHS.clear()
        _ANALYTICS_DB_REALPATHS.update(saved_realpaths)
        _TRACKED_ENGINE_CACHE.clear()
        await eng1.dispose()
        await eng2.dispose()


async def test_explicit_in_memory_engine_registration_persists_across_later_registrations(
    tmp_path: Path,
) -> None:
    """T-171: explicitly registered :memory: engine keeps tx tracking active after later unrelated registrations and remains GC-collectible."""
    import gc
    import time as time_mod
    import weakref

    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.core.analytics_db import (
        _ANALYTICS_DB_REALPATHS,
        _EXPLICIT_TRACKED_ENGINES,
        _TRACKED_ENGINE_CACHE,
        AnalyticsBase,
        register_analytics_tx_tracking,
    )

    saved_realpaths = set(_ANALYTICS_DB_REALPATHS)
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)
    mem_eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    other_eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'other_reg.db'}")
    ephemeral_eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    ephemeral_ref = weakref.ref(ephemeral_eng.sync_engine)

    try:
        async with mem_eng.begin() as c:
            await c.run_sync(AnalyticsBase.metadata.create_all)

        register_analytics_tx_tracking(mem_eng)

        # Acquire with session-owned nested writer BEFORE unrelated registrations.
        async with AsyncSession(mem_eng) as s_before:
            await s_before.begin_nested()
            await s_before.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('mem_before', 1)")
            )
            res_before = await acquire_run(
                SESSION_T,
                "codes:mem_before",
                "cn",
                t_now,
                win_end,
                3600,
                session=s_before,
                deadline=time_mod.monotonic() + 2.0,
            )
            assert res_before.outcome == "acquired"

        # Register an unrelated file path AND another engine (clearing _TRACKED_ENGINE_CACHE).
        register_analytics_tx_tracking(tmp_path / "unrelated_path.db")
        register_analytics_tx_tracking(other_eng)

        # Explicit :memory: registration MUST persist and unwind a session-owned nested writer cleanly!
        async with AsyncSession(mem_eng) as s_after:
            await s_after.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('mem_after_root', 2)")
            )
            await s_after.begin_nested()
            await s_after.execute(
                text("INSERT INTO analytics_meta (key, value) VALUES ('mem_after_sp', 3)")
            )
            res_after = await acquire_run(
                SESSION_T,
                "codes:mem_after",
                "cn",
                t_now,
                win_end,
                3600,
                session=s_after,
                deadline=time_mod.monotonic() + 2.0,
            )
            assert res_after.outcome == "acquired"

        async with AsyncSession(mem_eng) as chk:
            for k in ("mem_before", "mem_after_root", "mem_after_sp"):
                assert await chk.get(AnalyticsMeta, k) is None

        # Verify weak tracking allows disposed registered engines to be garbage-collected.
        register_analytics_tx_tracking(ephemeral_eng)
        assert ephemeral_eng.sync_engine in _EXPLICIT_TRACKED_ENGINES
        await ephemeral_eng.dispose()
        del ephemeral_eng
        gc.collect()
        assert ephemeral_ref() is None
    finally:
        _EXPLICIT_TRACKED_ENGINES.discard(mem_eng.sync_engine)
        _EXPLICIT_TRACKED_ENGINES.discard(other_eng.sync_engine)
        _ANALYTICS_DB_REALPATHS.clear()
        _ANALYTICS_DB_REALPATHS.update(saved_realpaths)
        _TRACKED_ENGINE_CACHE.clear()
        await mem_eng.dispose()
        await other_eng.dispose()


async def test_analytics_session_preserves_cancelled_error_when_pool_invalidate_raises_before_detach(
    env: JobTestEnv,
    tmp_path: Path,
) -> None:
    """T-174: pool invalidate listener raising ResourceClosedError before detachment after ROLLBACK denial + cancellation inside analytics_session() propagates CancelledError (not ProgrammingError), persists 0 rows, allows peer BEGIN IMMEDIATE, and drains checkedout() to 0."""
    import sqlite3
    import time as time_mod

    from sqlalchemy import event
    from sqlalchemy.exc import ResourceClosedError

    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    async def _run_invalidate_fault_mode(mode: str, fail_limit: int) -> None:
        one_slot_adb = AnalyticsDatabase(
            analytics_url=f"sqlite+aiosqlite:///{tmp_path / f'{mode}.db'}",
            primary_url=f"sqlite+aiosqlite:///{env.primary_path}",
            rate_limit_db_path=str(env.rl_path),
            pool_size=1,
            max_overflow=0,
        )
        try:
            assert await one_slot_adb.init_analytics_db() is True
            assert one_slot_adb._engine is not None
            sync_pool = one_slot_adb._engine.sync_engine.pool
            task_ref: list[asyncio.Task[object]] = []
            inv_calls = [0]

            def _raise_before_detach(dbapi_conn, conn_rec, exception):
                inv_calls[0] += 1
                if inv_calls[0] <= fail_limit:
                    if task_ref:
                        task_ref[0].cancel()
                    raise ResourceClosedError("injected invalidate failure before detach")

            event.listen(sync_pool, "invalidate", _raise_before_detach)
            try:

                async def _run_case() -> None:
                    async with one_slot_adb.analytics_session() as sess:
                        await sess.execute(
                            text(
                                "INSERT INTO analytics_meta (key, value) VALUES (:k, 1)"
                            ),
                            {"k": f"{mode}_root"},
                        )
                        await sess.begin_nested()
                        await sess.execute(
                            text(
                                "INSERT INTO analytics_meta (key, value) VALUES (:k, 2)"
                            ),
                            {"k": f"{mode}_sp1"},
                        )
                        conn = await sess.connection()
                        drv = (await conn.get_raw_connection()).driver_connection
                        rb_hits = [0]

                        def _allow_explain_deny_rollback(action, arg1, arg2, db, src):
                            if action == sqlite3.SQLITE_TRANSACTION and arg1 == "ROLLBACK":
                                rb_hits[0] += 1
                                if rb_hits[0] >= 2:
                                    return sqlite3.SQLITE_DENY
                            return sqlite3.SQLITE_OK

                        await drv.set_authorizer(_allow_explain_deny_rollback)
                        await acquire_run(
                            SESSION_T,
                            f"codes:{mode}",
                            "cn",
                            t_now,
                            win_end,
                            3600,
                            session=sess,
                            deadline=time_mod.monotonic() + 2.0,
                        )

                task = asyncio.create_task(_run_case())
                task_ref.append(task)
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                event.remove(sync_pool, "invalidate", _raise_before_detach)

            assert inv_calls[0] >= 1
            assert sync_pool.checkedout() == 0
            assert len(one_slot_adb._active_sessions) == 0

            # Peer must immediately acquire BEGIN IMMEDIATE (zero active writer) and see 0 leaked rows.
            async with one_slot_adb.analytics_session() as peer:
                await peer.execute(text("BEGIN IMMEDIATE"))
                await peer.execute(
                    text(
                        "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES (:k, 1)"
                    ),
                    {"k": f"{mode}_peer_ok"},
                )
                await peer.execute(text("COMMIT"))

            async with one_slot_adb.analytics_session() as chk:
                assert await chk.get(AnalyticsMeta, f"{mode}_peer_ok") is not None
                assert await chk.get(AnalyticsMeta, f"{mode}_root") is None
                assert await chk.get(AnalyticsMeta, f"{mode}_sp1") is None
        finally:
            await one_slot_adb.dispose_analytics_engine()

    await _run_invalidate_fault_mode("oneshot_invalidate_err", 1)
    await _run_invalidate_fault_mode("permanent_invalidate_err", 999)


async def test_analytics_session_preserves_first_cancelled_error_when_second_cancel_hits_initial_close(
    env: JobTestEnv,
    tmp_path: Path,
) -> None:
    """T-177: when a first tagged CancelledError exits analytics_session() and a second CancelledError hits initial session.close(), the original first CancelledError propagates and slots/sessions drain to 0."""
    import sqlite3
    import time as time_mod

    from sqlalchemy import event
    from sqlalchemy.exc import ResourceClosedError

    one_slot_adb = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{tmp_path / 'dual_cancel_close.db'}",
        primary_url=f"sqlite+aiosqlite:///{env.primary_path}",
        rate_limit_db_path=str(env.rl_path),
        pool_size=1,
        max_overflow=0,
    )
    t_now = _cn_utc(SESSION_T, 16, 0)
    win_end = _cn_utc(date(2026, 4, 21), 0, 0)

    try:
        assert await one_slot_adb.init_analytics_db() is True
        assert one_slot_adb._engine is not None
        sync_pool = one_slot_adb._engine.sync_engine.pool
        task_ref: list[asyncio.Task[object]] = []
        first_cancel_sent = [False]
        second_cancel_fired = [False]

        def _permanent_invalidate_err(dbapi_conn, conn_rec, exception):
            if task_ref and not first_cancel_sent[0]:
                first_cancel_sent[0] = True
                task_ref[0].cancel("first-cancel-tag")
            raise ResourceClosedError("permanent invalidate failure before detach")

        event.listen(sync_pool, "invalidate", _permanent_invalidate_err)
        try:

            async def _run_dual_cancel() -> None:
                async with one_slot_adb.analytics_session() as sess:
                    await sess.execute(
                        text(
                            "INSERT INTO analytics_meta (key, value) VALUES ('dual_c_root', 1)"
                        )
                    )
                    await sess.begin_nested()
                    await sess.execute(
                        text(
                            "INSERT INTO analytics_meta (key, value) VALUES ('dual_c_sp1', 2)"
                        )
                    )
                    conn = await sess.connection()
                    drv = (await conn.get_raw_connection()).driver_connection
                    rb_hits = [0]

                    def _allow_explain_deny_rollback(action, arg1, arg2, db, src):
                        if action == sqlite3.SQLITE_TRANSACTION and arg1 == "ROLLBACK":
                            rb_hits[0] += 1
                            if rb_hits[0] >= 2:
                                return sqlite3.SQLITE_DENY
                        return sqlite3.SQLITE_OK

                    await drv.set_authorizer(_allow_explain_deny_rollback)

                    # Trigger a SECOND tagged CancelledError right inside initial session.close()!
                    orig_close = sess.close

                    async def _close_with_second_cancel() -> None:
                        if not second_cancel_fired[0]:
                            second_cancel_fired[0] = True
                            task_ref[0].cancel("second-cancel-tag")
                            await asyncio.sleep(0)
                        await orig_close()

                    sess.close = _close_with_second_cancel  # type: ignore[method-assign]

                    await acquire_run(
                        SESSION_T,
                        "codes:dual_cancel_close",
                        "cn",
                        t_now,
                        win_end,
                        3600,
                        session=sess,
                        deadline=time_mod.monotonic() + 2.0,
                    )

            task = asyncio.create_task(_run_dual_cancel())
            task_ref.append(task)
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await task
        finally:
            event.remove(sync_pool, "invalidate", _permanent_invalidate_err)

        assert first_cancel_sent[0] is True
        assert second_cancel_fired[0] is True
        assert exc_info.value.args == ("first-cancel-tag",)
        assert sync_pool.checkedout() == 0
        assert len(one_slot_adb._active_sessions) == 0

        # Subsequent writer succeeds immediately and zero caller rows persisted.
        async with one_slot_adb.analytics_session() as peer:
            await peer.execute(text("BEGIN IMMEDIATE"))
            await peer.execute(
                text(
                    "INSERT OR REPLACE INTO analytics_meta (key, value) VALUES ('dual_c_peer_ok', 1)"
                )
            )
            await peer.execute(text("COMMIT"))

        async with one_slot_adb.analytics_session() as chk:
            assert await chk.get(AnalyticsMeta, "dual_c_peer_ok") is not None
            assert await chk.get(AnalyticsMeta, "dual_c_root") is None
            assert await chk.get(AnalyticsMeta, "dual_c_sp1") is None
    finally:
        await one_slot_adb.dispose_analytics_engine()
