"""Persisted multi-timeframe trend state, one row per ``(type, code)``.

Computed by the ``trend_streak_scan`` scheduler job from market klines and
upserted here. The table is market-global (no ``user_id``): trend state depends
only on the instrument's klines, so it is shared across all users. ``type`` and
the four signed-streak columns are indexed so a filter page can select by
instrument type and range-filter streaks (e.g. "futures trending up for >= 10
days"). Not-yet-warmed timeframe columns are nullable, distinct from a streak of
``0``.
"""

from datetime import datetime

from sqlalchemy import DateTime, Float, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class TrendState(Base):
    __tablename__ = "trend_state"
    __table_args__ = (
        UniqueConstraint("type", "code", name="uq_trend_state_type_code"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    as_of: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    # 2h timeframe
    s_2h: Mapped[float | None] = mapped_column(Float, nullable=True)
    streak_2h: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    ma20_2h: Mapped[float | None] = mapped_column(Float, nullable=True)
    ma60_2h: Mapped[float | None] = mapped_column(Float, nullable=True)

    # daily timeframe
    s_1d: Mapped[float | None] = mapped_column(Float, nullable=True)
    streak_1d: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    ma20_1d: Mapped[float | None] = mapped_column(Float, nullable=True)
    ma60_1d: Mapped[float | None] = mapped_column(Float, nullable=True)

    # weekly timeframe
    s_1w: Mapped[float | None] = mapped_column(Float, nullable=True)
    streak_1w: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    ma20_1w: Mapped[float | None] = mapped_column(Float, nullable=True)
    ma60_1w: Mapped[float | None] = mapped_column(Float, nullable=True)

    # monthly timeframe (stored lowercase to avoid SQLite case-insensitive
    # identifier clashes; maps to ``TrendStreak.s_1M`` etc.)
    s_1m: Mapped[float | None] = mapped_column(Float, nullable=True)
    streak_1m: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    ma20_1m: Mapped[float | None] = mapped_column(Float, nullable=True)
    ma60_1m: Mapped[float | None] = mapped_column(Float, nullable=True)

    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
