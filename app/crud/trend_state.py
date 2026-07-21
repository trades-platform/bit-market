"""CRUD for the market-global ``trend_state`` table.

``upsert_trend_state`` writes the latest :class:`TrendStreak` for one
``(type, code)`` (insert or overwrite). ``filter_by_streak`` powers the eventual
filter page: select by instrument ``type`` and range-filter one timeframe's
signed streak.
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud._bulk import bulk_upsert
from app.models.instrument import InstrumentType
from app.models.trend_state import TrendState
from app.services.analysis.trend_streak import TrendStreak

#: Map a timeframe label to its signed-streak column attribute on ``TrendState``.
_STREAK_COLUMNS = {
    "2h": "streak_2h",
    "1d": "streak_1d",
    "1w": "streak_1w",
    "1M": "streak_1m",
}


def _type_value(type: InstrumentType | str) -> str:
    return type.value if isinstance(type, InstrumentType) else str(type)


def _as_naive(ts: pd.Timestamp) -> datetime:
    """Convert a (possibly tz-aware) timestamp to a naive ``datetime``."""
    dt = pd.Timestamp(ts).to_pydatetime()
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def _row_fields(streak: TrendStreak) -> dict[str, object]:
    """Map a ``TrendStreak`` onto ``trend_state`` columns (monthly -> ``_1m``)."""
    return {
        "as_of": _as_naive(streak.as_of),
        "s_2h": streak.s_2h,
        "streak_2h": streak.streak_2h,
        "ma20_2h": streak.ma20_2h,
        "ma60_2h": streak.ma60_2h,
        "s_1d": streak.s_1d,
        "streak_1d": streak.streak_1d,
        "ma20_1d": streak.ma20_1d,
        "ma60_1d": streak.ma60_1d,
        "s_1w": streak.s_1w,
        "streak_1w": streak.streak_1w,
        "ma20_1w": streak.ma20_1w,
        "ma60_1w": streak.ma60_1w,
        "s_1m": streak.s_1M,
        "streak_1m": streak.streak_1M,
        "ma20_1m": streak.ma20_1M,
        "ma60_1m": streak.ma60_1M,
    }


async def upsert_trend_state(
    session: AsyncSession,
    type: InstrumentType | str,
    code: str,
    streak: TrendStreak,
) -> TrendState:
    """Insert or overwrite the trend state for ``(type, code)``."""
    type_value = _type_value(type)
    existing = (
        await session.execute(
            select(TrendState).where(
                TrendState.type == type_value, TrendState.code == code
            )
        )
    ).scalar_one_or_none()

    fields = _row_fields(streak)
    if existing is None:
        row = TrendState(type=type_value, code=code, **fields)
        session.add(row)
    else:
        for key, value in fields.items():
            setattr(existing, key, value)
        row = existing

    await session.commit()
    await session.refresh(row)
    return row


async def upsert_trend_state_many(
    session: AsyncSession,
    rows: list[tuple[InstrumentType | str, str, TrendStreak]],
) -> int:
    """Bulk insert/overwrite trend state for many ``(type, code)``.

    One ``INSERT ... ON CONFLICT (type, code) DO UPDATE`` and one commit for the
    whole batch, replacing the per-row select/commit/refresh. Returns rows written.
    """
    return await bulk_upsert(
        session,
        TrendState,
        ["type", "code"],
        [(_type_value(t), code, streak) for t, code, streak in rows],
        _row_fields,
    )


async def filter_by_streak(
    session: AsyncSession,
    *,
    timeframe: str = "1d",
    min_streak: int | None = None,
    max_streak: int | None = None,
    type: InstrumentType | str | None = None,
) -> list[TrendState]:
    """Range-filter codes by one timeframe's signed streak, optionally by type."""
    attr = _STREAK_COLUMNS.get(timeframe)
    if attr is None:
        raise ValueError(
            f"unknown timeframe '{timeframe}'; expected one of {sorted(_STREAK_COLUMNS)}"
        )
    column = getattr(TrendState, attr)

    stmt = select(TrendState)
    if type is not None:
        stmt = stmt.where(TrendState.type == _type_value(type))
    if min_streak is not None:
        stmt = stmt.where(column >= min_streak)
    if max_streak is not None:
        stmt = stmt.where(column <= max_streak)

    result = await session.execute(stmt.order_by(TrendState.type, TrendState.code))
    return list(result.scalars().all())


async def list_by_codes(
    session: AsyncSession, codes: list[str]
) -> list[TrendState]:
    """Return persisted trend-state rows for the given codes (any type)."""
    if not codes:
        return []
    result = await session.execute(
        select(TrendState).where(TrendState.code.in_(codes))
    )
    return list(result.scalars().all())

