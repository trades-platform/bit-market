"""Daily indicator snapshot, ledger, roster, retry intent, and override models.

Schema mirrors openspec ``daily-indicator-snapshots`` design D2 verbatim.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    CHAR,
    Boolean,
    Date,
    DateTime,
    Float,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.analytics_db import AnalyticsBase


class DailyIndicator(AnalyticsBase):
    """Per-session, per-instrument direct strength indicators (19 columns, WITHOUT ROWID)."""

    __tablename__ = "daily_indicators"
    __table_args__ = (
        Index("ix_daily_indicators_type_code_date", "type", "code", "session_date"),
        {"sqlite_with_rowid": False},
    )

    session_date: Mapped[date] = mapped_column(Date, primary_key=True)
    type: Mapped[str] = mapped_column(String(16), primary_key=True)
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    last_bar_date: Mapped[date] = mapped_column(Date, nullable=False)
    is_fresh: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # 0 provisional | 1 reconciled | 2 verified; stale rows always 0.
    finality: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    bar_fp: Mapped[str | None] = mapped_column(CHAR(16), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    bars_count: Mapped[int] = mapped_column(Integer, nullable=False)
    gapped: Mapped[bool] = mapped_column(Boolean, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    calc_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    close: Mapped[float | None] = mapped_column(Float, nullable=True)
    amount_20d_med: Mapped[float | None] = mapped_column(Float, nullable=True)
    slope20: Mapped[float | None] = mapped_column(Float, nullable=True)
    slope26: Mapped[float | None] = mapped_column(Float, nullable=True)
    eff25: Mapped[float | None] = mapped_column(Float, nullable=True)
    rsrs_z40: Mapped[float | None] = mapped_column(Float, nullable=True)
    rsrs_z120: Mapped[float | None] = mapped_column(Float, nullable=True)


class DailyIndicatorDayStats(AnalyticsBase):
    """Per-(session_date, type) row & finality counters (WITHOUT ROWID)."""

    __tablename__ = "daily_indicator_day_stats"
    __table_args__ = (
        Index("ix_day_stats_type_date", "type", "session_date"),
        Index(
            "ix_day_stats_settled",
            "type",
            "session_date",
            sqlite_where=text("provisional_rows = 0 AND reconciled_rows > 0"),
        ),
        {"sqlite_with_rowid": False},
    )

    session_date: Mapped[date] = mapped_column(Date, primary_key=True)
    type: Mapped[str] = mapped_column(String(16), primary_key=True)
    rows: Mapped[int] = mapped_column(Integer, nullable=False)
    # Fresh rows only: finality == 0 vs finality >= 1.
    provisional_rows: Mapped[int] = mapped_column(Integer, nullable=False)
    reconciled_rows: Mapped[int] = mapped_column(Integer, nullable=False)


class DailyIndicatorSettledCovered(AnalyticsBase):
    """Materialized settled & full-scope-covered dates for O(1) latest-date lookup."""

    __tablename__ = "daily_indicator_settled_covered"
    __table_args__ = ({"sqlite_with_rowid": False},)

    type: Mapped[str] = mapped_column(String(16), primary_key=True)
    session_date: Mapped[date] = mapped_column(Date, primary_key=True)
    scope_key: Mapped[str] = mapped_column(String(64), nullable=False)


class DailyIndicatorRun(AnalyticsBase):
    """Per-(session_date, scope_key) scan ledger, lease, and coverage counts."""

    __tablename__ = "daily_indicator_runs"
    __table_args__ = (
        UniqueConstraint("session_date", "scope_key", name="uq_daily_indicator_runs_date_scope"),
        Index("ix_daily_indicator_runs_scope_status_date", "scope_key", "status", "session_date"),
        Index("ix_daily_indicator_runs_status_lease", "status", "lease_until"),
    )

    run_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_date: Mapped[date] = mapped_column(Date, nullable=False)
    scope_key: Mapped[str] = mapped_column(String(64), nullable=False)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    job_fingerprint: Mapped[str | None] = mapped_column(CHAR(16), nullable=True)
    venue: Mapped[str] = mapped_column(String(16), nullable=False)
    # running | complete | partial | unreconciled | interrupted | non_session | failed
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    expected: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fresh: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stale: Mapped[int | None] = mapped_column(Integer, nullable=True)
    missing: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provisional: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reconciled: Mapped[int | None] = mapped_column(Integer, nullable=True)
    verified: Mapped[int | None] = mapped_column(Integer, nullable=True)
    written: Mapped[int | None] = mapped_column(Integer, nullable=True)
    requests: Mapped[int | None] = mapped_column(Integer, nullable=True)
    excluded_bse: Mapped[int | None] = mapped_column(Integer, nullable=True)
    excluded_non_etf: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    reconcile_runs: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    verify_runs: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    owner_subject: Mapped[str | None] = mapped_column(String(36), nullable=True)
    group_uuid: Mapped[str | None] = mapped_column(String(36), nullable=True)
    run_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    run_deadline_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finalize_by: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    roster_state: Mapped[str] = mapped_column(
        String(8), nullable=False, default="none", server_default="none"
    )
    roster_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    roster_hash: Mapped[str | None] = mapped_column(String(16), nullable=True)
    finality_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    adjustment: Mapped[str] = mapped_column(
        String(8), nullable=False, default="qfq", server_default="qfq"
    )
    calculator_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class DailyIndicatorRunMember(AnalyticsBase):
    """Atomically published fixed roster members for a run (WITHOUT ROWID)."""

    __tablename__ = "daily_indicator_run_members"
    __table_args__ = ({"sqlite_with_rowid": False},)

    run_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    type: Mapped[str] = mapped_column(String(16), primary_key=True)
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    market: Mapped[str | None] = mapped_column(String(32), nullable=True)
    exchange: Mapped[str] = mapped_column(String(8), nullable=False)


class DailyIndicatorRetryIntent(AnalyticsBase):
    """Immutable reconcile/verify follow-up intents dispatched by the sweeper."""

    __tablename__ = "daily_indicator_retry_intents"
    __table_args__ = (
        UniqueConstraint("run_id", "kind", "seq", name="uq_retry_intents_run_kind_seq"),
        Index("ix_retry_intents_state_date", "state", "session_date"),
        Index(
            "uq_retry_intents_open_run_kind",
            "run_id",
            "kind",
            unique=True,
            sqlite_where=text("state IN ('pending', 'dispatching', 'claimed')"),
        ),
    )

    intent_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(Integer, nullable=False)
    session_date: Mapped[date] = mapped_column(Date, nullable=False)
    scope_key: Mapped[str] = mapped_column(String(64), nullable=False)
    # reconcile | verify
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    job_id: Mapped[int] = mapped_column(Integer, nullable=False)
    job_fingerprint: Mapped[str] = mapped_column(CHAR(16), nullable=False)
    seq: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    # pending | dispatching | claimed | consumed | rejected | retired | abandoned | expired
    state: Mapped[str] = mapped_column(String(12), nullable=False)
    dispatch_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    claimed_by_run_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)


class DailyIndicatorRosterOverride(AnalyticsBase):
    """Audited roster-floor override records (at most one pending per domain/exchange)."""

    __tablename__ = "daily_indicator_roster_overrides"
    __table_args__ = (
        Index(
            "uq_roster_overrides_pending",
            "domain",
            "exchange",
            unique=True,
            sqlite_where=text("consumed_by_run_id IS NULL AND superseded_by IS NULL"),
        ),
    )

    override_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    domain: Mapped[str] = mapped_column(String(8), nullable=False)
    exchange: Mapped[str] = mapped_column(String(8), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(64), nullable=False)
    prior_anchor: Mapped[int | None] = mapped_column(Integer, nullable=True)
    new_anchor: Mapped[int] = mapped_column(Integer, nullable=False)
    prior_gate_count: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    consumed_by_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    superseded_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
