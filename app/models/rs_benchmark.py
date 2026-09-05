"""Catalogue of benchmark indices that stock relative strength is measured against.

《笑傲牛熊》-style relative strength is always "stock vs a benchmark": this
table holds the chooser side of that pairing — the benchmark indices seeded
at startup (``app/services/rs_benchmarks.py``): the equity/sector family
under ``cn_index`` and the 南华 commodity family under ``cn_future_index``.
Rows are
market-global (no ``user_id``) because a benchmark's identity does not vary
per user. ``market`` is the domain its klines are fetched under (default
``cn_index``) and drives the benchmark fetch routing; ``enabled`` disables a
benchmark without deleting it, and
seeding is insert-missing-by-code only, so operator edits (rename, disable,
reorder) survive restarts.
"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class RsBenchmark(Base):
    __tablename__ = "rs_benchmarks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(16), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Market domain the benchmark's klines are fetched under.
    market: Mapped[str] = mapped_column(String(32), nullable=False, default="cn_index")
    #: Disabled benchmarks are excluded from RS defaults; their existing
    #: ``relative_strength_map`` rows are left untouched.
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
