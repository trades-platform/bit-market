from datetime import datetime
from enum import Enum
from uuid import uuid4

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class InstrumentType(str, Enum):
    ETF = "etf"
    CN_STOCK = "cn_stock"
    HK_STOCK = "hk_stock"
    US_STOCK = "us_stock"
    FUTURES = "futures"
    SECTOR = "sector"


class Instrument(Base):
    __tablename__ = "instruments"
    __table_args__ = (
        UniqueConstraint("user_id", "type", "code", name="uq_instruments_user_type_code"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    type: Mapped[InstrumentType] = mapped_column(String(16), nullable=False)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: Backend market domain routing this instrument's klines, where it cannot be
    #: worked out from ``type`` and ``code``.
    #:
    #: Set only for 板块 boards, whose domain (``cn_industry`` … ``cn_sw_l3``)
    #: appears nowhere else on the row -- it survives only as the name of the
    #: category group the sync put the board in, and that name is operator-
    #: editable. A fetch path must not depend on a display label, so the domain
    #: is recorded here at the moment the sync knows it.
    #:
    #: NULL for every other type, deliberately: a futures domain follows from the
    #: code's suffix and an overseas one from the type, and storing a derivable
    #: value only invites the stored and the derived to disagree.
    market: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    group_links: Mapped[list["InstrumentGroupLink"]] = relationship(
        back_populates="instrument", cascade="all, delete-orphan"
    )
    holding: Mapped["Holding | None"] = relationship(
        back_populates="instrument", cascade="all, delete-orphan"
    )


class Group(Base):
    __tablename__ = "groups"
    __table_args__ = (
        UniqueConstraint("user_id", "type", "name", name="uq_groups_user_type_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    type: Mapped[InstrumentType] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: Non-reusable RFC 4122 UUID4 identity (forms analytics ``group:<uuid>`` scope keys).
    uuid: Mapped[str | None] = mapped_column(
        String(36), unique=True, index=True, nullable=True, default=lambda: str(uuid4())
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    instrument_links: Mapped[list["InstrumentGroupLink"]] = relationship(
        back_populates="group", cascade="all, delete-orphan"
    )


class InstrumentGroupLink(Base):
    __tablename__ = "instrument_group_links"
    __table_args__ = (
        UniqueConstraint(
            "group_id", "instrument_id", name="uq_instrument_group_links_group_instrument"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("groups.id", ondelete="CASCADE"), index=True, nullable=False
    )
    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), index=True, nullable=False
    )

    group: Mapped["Group"] = relationship(back_populates="instrument_links")
    instrument: Mapped["Instrument"] = relationship(back_populates="group_links")


class Holding(Base):
    __tablename__ = "holdings"
    __table_args__ = (
        UniqueConstraint("user_id", "instrument_id", name="uq_holdings_user_instrument"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), index=True, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    # Reserved for a future change: quantity, avg_cost

    instrument: Mapped["Instrument"] = relationship(back_populates="holding")
