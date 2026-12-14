"""Scheduler persistence models: scheduled jobs, run audit, and the alert feed.

These tables are the single source of truth for the dedicated scheduler process
(``python -m app.scheduler``). The scheduler reconciles its in-memory schedule
against ``scheduled_jobs`` on a periodic reload; job *code* is never stored here,
only a ``job_name`` reference into the code-side job registry.
"""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ScheduledJob(Base):
    """A single, operator-editable scheduled task.

    ``job_name`` references a function registered in the job registry. ``code``
    and ``frequency`` say which instrument and which kline period the job analyzes.
    Operator-managed jobs always target a single ``code``; the column stays
    nullable only so the internal pre-warmer's bookkeeping can ignore it.
    ``trigger_kind`` is ``"fixed_time"`` or ``"windowed"``;
    ``trigger_params`` and ``params`` are JSON blobs interpreted by the trigger
    builder and the job function respectively. ``last_state`` persists the
    function's returned state across runs (e.g. a consecutive-hit counter).
    """

    __tablename__ = "scheduled_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    job_name: Mapped[str] = mapped_column(String(128), nullable=False)
    code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    frequency: Mapped[str] = mapped_column(String(16), nullable=False)
    trigger_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    trigger_params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    channels: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Set by the web API when an operator asks for an immediate run; the scheduler
    # process fires a one-shot and clears it on its next reconcile (~60s).
    run_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: Who asked for the pending manual run (username for display/logs, and the stable user id that
    #: authorises it), stored with ``run_requested_at`` in one commit: a restricted agent preset is
    #: checked against *that user id* where the run uses it (``jobs/trend_insight.py``).
    run_requested_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    run_requested_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Non-reusable RFC 4122 UUID4 row incarnation generated on insert and never
    #: overwritten on update; fences manual requests and retry-intent fingerprints.
    incarnation: Mapped[str | None] = mapped_column(
        String(36), unique=True, index=True, nullable=True, default=lambda: str(uuid4())
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class JobRun(Base):
    """Audit row written for every job execution (one per run)."""

    __tablename__ = "job_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("scheduled_jobs.id", ondelete="CASCADE"), index=True, nullable=False
    )
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # "ok" | "error" | "skipped"
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Alert(Base):
    """In-app alert feed populated by the ``db`` notification channel."""

    __tablename__ = "alerts"
    __table_args__ = (
        Index("ix_alerts_created_at_id", "created_at", "id"),
        Index("ix_alerts_read_at_created_at_id", "read_at", "created_at", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int | None] = mapped_column(
        ForeignKey("scheduled_jobs.id", ondelete="SET NULL"), index=True, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
