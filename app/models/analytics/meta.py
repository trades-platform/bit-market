"""Analytics DB metadata and cross-process lease lock models."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.analytics_db import AnalyticsBase


class AnalyticsMeta(AnalyticsBase):
    """Monotonic counters and persistent anchors in ``data/analytics.db``.

    Keys include ``snapshot_revision``, ``roster_anchor:{domain}:{exchange}``,
    and ``roster_config_seen:{domain}:{exchange}``.
    """

    __tablename__ = "analytics_meta"

    key: Mapped[str] = mapped_column(String(48), primary_key=True)
    value: Mapped[int] = mapped_column(Integer, nullable=False)


class AnalyticsLock(AnalyticsBase):
    """Cross-process lease locks (``daily_indicators_scan``, ``retry_sweeper``)."""

    __tablename__ = "analytics_locks"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    holder_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    holder_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
