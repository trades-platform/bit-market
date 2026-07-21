"""CRUD for the market-global ``ma_proximity_state`` table.

``upsert_ma_proximity_state`` writes the latest :class:`MaProximity` for one
``(type, code, timeframe)`` (insert or overwrite). ``filter_ma_proximity`` powers
the proximity filter page: select by timeframe + instrument ``type`` and combine
a proximity band, a minimum convergence-bar count, MA-angle bounds (trend
direction) and an above/below side into the "slowly approaching MA" definition
the caller wants. No threshold is baked in here — every filter is optional.
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud._bulk import bulk_upsert
from app.models.instrument import InstrumentType
from app.models.ma_proximity_state import MaProximityState
from app.services.analysis.ma_proximity import MaProximity

#: Which MA the query targets, mapped to its deviation / convergence / angle
#: columns on ``MaProximityState``.
_TARGET_COLUMNS = {
    "ma20": {"dist": "dist_ma20", "conv": "conv_ma20", "angle": "ma20_angle"},
    "ma60": {"dist": "dist_ma60", "conv": "conv_ma60", "angle": "ma60_angle"},
}


def _type_value(type: InstrumentType | str) -> str:
    return type.value if isinstance(type, InstrumentType) else str(type)


def _as_naive(ts: pd.Timestamp) -> datetime:
    """Convert a (possibly tz-aware) timestamp to a naive ``datetime``."""
    dt = pd.Timestamp(ts).to_pydatetime()
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def _row_fields(prox: MaProximity) -> dict[str, object]:
    """Map a :class:`MaProximity` onto ``ma_proximity_state`` columns."""
    return {
        "as_of": _as_naive(prox.as_of),
        "close": prox.close,
        "ma20": prox.ma20,
        "ma60": prox.ma60,
        "ma20_angle": prox.ma20_angle,
        "ma60_angle": prox.ma60_angle,
        "dist_ma20": prox.dist_ma20,
        "dist_ma60": prox.dist_ma60,
        "conv_ma20": prox.conv_ma20,
        "conv_ma60": prox.conv_ma60,
    }


async def upsert_ma_proximity_state(
    session: AsyncSession,
    type: InstrumentType | str,
    code: str,
    timeframe: str,
    prox: MaProximity,
) -> MaProximityState:
    """Insert or overwrite the proximity state for ``(type, code, timeframe)``."""
    type_value = _type_value(type)
    existing = (
        await session.execute(
            select(MaProximityState).where(
                MaProximityState.type == type_value,
                MaProximityState.code == code,
                MaProximityState.timeframe == timeframe,
            )
        )
    ).scalar_one_or_none()

    fields = _row_fields(prox)
    if existing is None:
        row = MaProximityState(
            type=type_value, code=code, timeframe=timeframe, **fields
        )
        session.add(row)
    else:
        for key, value in fields.items():
            setattr(existing, key, value)
        row = existing

    await session.commit()
    await session.refresh(row)
    return row


async def upsert_ma_proximity_state_many(
    session: AsyncSession,
    rows: list[tuple[InstrumentType | str, str, str, MaProximity]],
) -> int:
    """Bulk insert/overwrite proximity state for many ``(type, code, timeframe)``.

    One ``INSERT ... ON CONFLICT (type, code, timeframe) DO UPDATE`` and one
    commit for the whole batch — replacing the per-row select/commit/refresh that
    made ``ma_proximity_scan`` commit ~20k times per run. Returns rows written.
    """
    return await bulk_upsert(
        session,
        MaProximityState,
        ["type", "code", "timeframe"],
        [(_type_value(t), code, tf, prox) for t, code, tf, prox in rows],
        _row_fields,
    )


async def filter_ma_proximity(
    session: AsyncSession,
    *,
    timeframe: str = "1d",
    target: str = "ma20",
    type: InstrumentType | str | None = None,
    band: float | None = None,
    min_conv: int | None = None,
    min_angle: float | None = None,
    max_angle: float | None = None,
    side: str = "any",
    order: str = "asc",
) -> list[MaProximityState]:
    """Filter proximity rows into a "slowly approaching MA" hit list.

    All filters are optional and combine with AND. ``band`` bounds the absolute
    deviation ``|dist|``; ``min_conv`` requires at least that many converging
    bars; ``min_angle``/``max_angle`` bound the MA angle (positive = rising
    trend, negative = falling); ``side`` keeps only above/below the MA. Results
    are ordered by ``|dist|`` — closest to the MA first when ``order="asc"``.
    """
    cols = _TARGET_COLUMNS.get(target)
    if cols is None:
        raise ValueError(
            f"unknown target '{target}'; expected one of {sorted(_TARGET_COLUMNS)}"
        )
    if side not in {"above", "below", "any"}:
        raise ValueError(f"unknown side '{side}'; expected above|below|any")

    dist_col = getattr(MaProximityState, cols["dist"])
    conv_col = getattr(MaProximityState, cols["conv"])
    angle_col = getattr(MaProximityState, cols["angle"])

    stmt = select(MaProximityState).where(MaProximityState.timeframe == timeframe)
    if type is not None:
        stmt = stmt.where(MaProximityState.type == _type_value(type))
    if band is not None:
        # |dist| <= band  <=>  -band <= dist <= band (NULL dist drops out).
        stmt = stmt.where(dist_col.between(-band, band))
    if min_conv is not None:
        stmt = stmt.where(conv_col >= min_conv)
    if min_angle is not None:
        stmt = stmt.where(angle_col >= min_angle)
    if max_angle is not None:
        stmt = stmt.where(angle_col <= max_angle)
    if side == "above":
        stmt = stmt.where(dist_col > 0)
    elif side == "below":
        stmt = stmt.where(dist_col < 0)

    ordered = func.abs(dist_col).asc() if order == "asc" else func.abs(dist_col).desc()
    result = await session.execute(
        stmt.order_by(ordered, MaProximityState.type, MaProximityState.code)
    )
    return list(result.scalars().all())


async def list_by_codes(
    session: AsyncSession, codes: list[str]
) -> list[MaProximityState]:
    """Return persisted proximity rows for the given codes (all timeframes)."""
    if not codes:
        return []
    result = await session.execute(
        select(MaProximityState)
        .where(MaProximityState.code.in_(codes))
        .order_by(MaProximityState.code, MaProximityState.timeframe)
    )
    return list(result.scalars().all())

