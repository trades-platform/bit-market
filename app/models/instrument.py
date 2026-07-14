from datetime import datetime
from enum import Enum

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class InstrumentType(str, Enum):
    ETF = "etf"
    CN_STOCK = "cn_stock"
    HK_STOCK = "hk_stock"
    US_STOCK = "us_stock"
    FUTURES = "futures"
    OPTION = "option"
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
