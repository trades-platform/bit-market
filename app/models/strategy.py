"""Managed momentum strategies and their run records (separate from scheduled jobs).

A strategy is evaluated by the scheduler process on its own ``fixed_time`` trigger (or on a
run-now request); every evaluation is logged in ``strategy_runs`` (display only, never read back).
The paper account lives in ``strategy_days``: the first run replays from the start date and stores
every settled day, later runs resume from the latest stored day and store only the new ones
(design D18).
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.compressed_json import CompressedJSON
from app.core.database import Base

DEFAULT_TRIGGER_PARAMS = {"time": "15:30:00", "days": "weekdays"}


class Strategy(Base):
    __tablename__ = "strategies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    # Optional operator label for filtering; like ``name`` it never resets the paper account.
    category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    preset: Mapped[str] = mapped_column(String(64), nullable=False)
    # 'preset' (the preset's default pool, D19) or 'pool' (a strategy pool, read live at each run).
    pool_kind: Mapped[str] = mapped_column(String(8), nullable=False, default="preset")
    pool_id: Mapped[int | None] = mapped_column(
        ForeignKey("strategy_pools.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    # Legacy 'group' / 'list' pools: emptied when strategy_pool.migrate_legacy_pools converts them.
    group_id: Mapped[int | None] = mapped_column(
        ForeignKey("groups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    pool_codes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    initial_capital: Mapped[float] = mapped_column(Float, nullable=False)
    commission_rate: Mapped[float] = mapped_column(Float, nullable=False, default=0.000085)
    min_commission: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    slippage_rate: Mapped[float] = mapped_column(Float, nullable=False, default=0.001)
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    # Close mode only: the next bar's close or open.
    fill_price: Mapped[str] = mapped_column(String(8), nullable=False, default="close")
    # 'close' or an intraday cutoff label 'HH:MM'.
    signal_time: Mapped[str] = mapped_column(String(8), nullable=False, default="close")
    trigger_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="fixed_time")
    trigger_params: Mapped[dict] = mapped_column(JSON, nullable=False, default=lambda: dict(DEFAULT_TRIGGER_PARAMS))
    alert_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    alert_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="every")
    channels: Mapped[list] = mapped_column(JSON, nullable=False, default=lambda: ["db"])
    alert_params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Latest unserved run-now request; cleared only together with committing the run that served it.
    run_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class StrategyPool(Base):
    """A named, ordered instrument list strategies run on (global, like strategies)."""

    __tablename__ = "strategy_pools"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class StrategyPoolMember(Base):
    """One pool entry; ``position`` is the tie-break order of the momentum ranking."""

    __tablename__ = "strategy_pool_members"
    __table_args__ = (UniqueConstraint("pool_id", "code", name="uq_strategy_pool_members_pool_code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pool_id: Mapped[int] = mapped_column(
        ForeignKey("strategy_pools.id", ondelete="CASCADE"), nullable=False, index=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    code: Mapped[str] = mapped_column(String(32), nullable=False)


class StrategyRun(Base):
    __tablename__ = "strategy_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[int] = mapped_column(
        ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)
    served_request_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    as_of: Mapped[date | None] = mapped_column(Date, nullable=True)
    signal_basis: Mapped[str | None] = mapped_column(String(16), nullable=True)
    late: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    portfolio_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    nav: Mapped[float | None] = mapped_column(Float, nullable=True)
    cash: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_cash_weight: Mapped[float | None] = mapped_column(Float, nullable=True)
    actual_cash_weight: Mapped[float | None] = mapped_column(Float, nullable=True)
    order_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    alert_status: Mapped[str] = mapped_column(String(16), nullable=False, default="not_requested")
    alert_channels: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    headline: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict | None] = mapped_column(CompressedJSON, nullable=True)
    # 'bootstrap' (full replay), 'advance' (resumed from the stored book) or 'preview' (stored nothing).
    run_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    days_committed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    committed_through: Mapped[date | None] = mapped_column(Date, nullable=True)


class StrategyDay(Base):
    """One committed trading day of a strategy's paper account (written once, never re-applied)."""

    __tablename__ = "strategy_days"
    __table_args__ = (UniqueConstraint("strategy_id", "date", name="uq_strategy_days_strategy_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[int] = mapped_column(
        ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    date: Mapped[date] = mapped_column(Date, nullable=False)
    # sha256 of the reset-relevant definition the day was computed under (crud.strategy.book_key).
    book_key: Mapped[str] = mapped_column(String(64), nullable=False)
    # The day's bar was synthesized from today's minutes (a live cutoff fill).
    synthesized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    nav: Mapped[float] = mapped_column(Float, nullable=False)
    portfolio_value: Mapped[float] = mapped_column(Float, nullable=False)
    cash: Mapped[float] = mapped_column(Float, nullable=False)
    # The resumable book after the day (runtime.book_to_json); only the latest day's is kept ({} on older days).
    state: Mapped[dict] = mapped_column(CompressedJSON, nullable=False)
    # What the UI and alerts show for the day (presentation.day_view; slim v2 on historical days).
    view: Mapped[dict] = mapped_column(CompressedJSON, nullable=False)
    run_id: Mapped[int | None] = mapped_column(
        ForeignKey("strategy_runs.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
