"""Persisted price-to-MA proximity state, one row per ``(type, code, timeframe)``.

Computed by the ``ma_proximity_scan`` scheduler job from market klines and
upserted here. The table is market-global (no ``user_id``): proximity depends
only on the instrument's klines, so it is shared across all users. ``type`` is
an :class:`~app.models.instrument.InstrumentType` value, so A-shares
(``cn_stock``), HK (``hk_stock``) and US (``us_stock``) never collide even when
their codes do — the unique key carries ``type``. ``type`` and the deviation /
convergence columns are indexed so a filter page can select by instrument type
and range-filter "approaching MA" hits. Not-yet-warmed MA60 fields are nullable,
distinct from a convergence count of ``0``.
"""

from datetime import datetime

from sqlalchemy import (
    DateTime,
    Float,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class MaProximityState(Base):
    __tablename__ = "ma_proximity_state"
    __table_args__ = (
        UniqueConstraint("type", "code", "timeframe", name="uq_ma_proximity_type_code_tf"),
        Index("ix_ma_proximity_type_tf", "type", "timeframe"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    #: K-line timeframe this row covers: ``"2h"`` / ``"1d"`` / ``"1w"`` / ``"1M"``.
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    as_of: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    close: Mapped[float] = mapped_column(Float, nullable=False)

    ma20: Mapped[float | None] = mapped_column(Float, nullable=True)
    ma60: Mapped[float | None] = mapped_column(Float, nullable=True)
    ma20_angle: Mapped[float | None] = mapped_column(Float, nullable=True)
    ma60_angle: Mapped[float | None] = mapped_column(Float, nullable=True)

    #: Signed deviation ``(close − MA) / MA × 100`` (%).
    dist_ma20: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    dist_ma60: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    #: Trailing consecutive bars closing in on the MA; ``0`` = not approaching.
    conv_ma20: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    conv_ma60: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)

    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
