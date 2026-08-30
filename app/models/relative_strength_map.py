"""Per-stock benchmark assignment for relative strength.

One row per ``(type, code, benchmark_code)`` answers "which benchmark index is
this stock's relative strength measured against" — a stock tracked against all
nine seeded benchmarks carries nine rows. Market-global (no ``user_id``):
relative strength depends only on the pair's klines.

Exactly one row per ``(type, code)`` carries ``is_default`` — the stock's
default benchmark, persisted and user-changeable through the
``PUT /api/v1/relative-strength/{type}/{code}/default`` endpoint. The
partial unique index enforces "exactly one" at the database level, so even a
buggy or concurrent writer cannot leave two defaults. The table is
assignment-only: no RS values are stored (they are computed per request), and
rows are created lazily (default materialization) or by the default-set
endpoint — never deleted automatically.
"""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class RelativeStrengthMap(Base):
    __tablename__ = "relative_strength_map"
    __table_args__ = (
        UniqueConstraint("type", "code", "benchmark_code", name="uq_rs_map_type_code_bench"),
        Index("ix_rs_map_bench", "benchmark_code"),
        # Exactly one default per (type, code), enforced by the DB itself: a
        # partial unique index over the flagged rows only.
        Index(
            "uq_rs_map_type_code_default",
            "type",
            "code",
            unique=True,
            sqlite_where=text("is_default = 1"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    #: The benchmark's code in ``rs_benchmarks`` (no FK: consistency holds by
    #: construction because writers iterate catalogue rows).
    benchmark_code: Mapped[str] = mapped_column(String(16), nullable=False)
    #: Whether this pair is the stock's default benchmark (exactly one per
    #: stock, DB-enforced).
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
