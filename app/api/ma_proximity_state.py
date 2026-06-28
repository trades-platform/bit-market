"""Read API for the market-global ``ma_proximity_state`` table.

Surfaces the price-to-MA proximity snapshots computed by the
``ma_proximity_scan`` scheduler job so the frontend can filter instruments that
are *slowly approaching* an MA on a given timeframe. The hit definition is
assembled from optional query params — a proximity ``band`` (``|dist|`` upper
bound), a minimum convergence-bar count ``min_conv``, MA-angle bounds
``min_angle`` / ``max_angle`` (trend direction: positive = rising, negative =
falling) and an above / below ``side`` — so thresholds are tuned at the URL
without re-running the job. Names are enriched from the requesting user's own
instrument list, falling back to the bare code for not-yet-tracked symbols.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, field_serializer
from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_db
from app.crud.ma_proximity_state import filter_ma_proximity
from app.models.instrument import Instrument, InstrumentType
from app.models.ma_proximity_state import MaProximityState
from app.models.user import User

router = APIRouter(prefix="/ma-proximity-states", tags=["ma-proximity-states"])

#: Selectable timeframes stored as the ``timeframe`` column.
_TIMEFRAMES = {"2h", "1d", "1w", "1M"}
#: Selectable MA targets and the snapshot field each yields for display.
_TARGETS = {"ma20", "ma60"}


class MaProximityItem(BaseModel):
    type: str
    code: str
    name: str
    as_of: datetime
    close: float
    ma20: float | None
    ma60: float | None
    ma20_angle: float | None
    ma60_angle: float | None
    dist_ma20: float | None
    dist_ma60: float | None
    conv_ma20: int
    conv_ma60: int

    @field_serializer("close", "ma20", "ma60")
    def _round4(self, value: float | None) -> float | None:
        return round(value, 4) if value is not None else None

    @field_serializer("dist_ma20", "dist_ma60", "ma20_angle", "ma60_angle")
    def _round2(self, value: float | None) -> float | None:
        return round(value, 2) if value is not None else None


class MaProximityResponse(BaseModel):
    timeframe: str
    target: str
    count: int
    results: list[MaProximityItem]


async def _name_map(
    session: AsyncSession, user_id: int, rows: list[MaProximityState]
) -> dict[tuple[str, str], str]:
    """Resolve display names from the user's own instruments, keyed by (type, code)."""
    if not rows:
        return {}
    pairs = {(row.type, row.code) for row in rows}
    result = await session.execute(
        select(Instrument.type, Instrument.code, Instrument.name).where(
            Instrument.user_id == user_id,
            tuple_(Instrument.type, Instrument.code).in_(list(pairs)),
        )
    )
    return {(str(t), c): n for t, c, n in result.all()}


def _item(row: MaProximityState, name: str) -> MaProximityItem:
    return MaProximityItem(
        type=row.type,
        code=row.code,
        name=name,
        as_of=row.as_of,
        close=row.close,
        ma20=row.ma20,
        ma60=row.ma60,
        ma20_angle=row.ma20_angle,
        ma60_angle=row.ma60_angle,
        dist_ma20=row.dist_ma20,
        dist_ma60=row.dist_ma60,
        conv_ma20=row.conv_ma20,
        conv_ma60=row.conv_ma60,
    )


@router.get("", response_model=MaProximityResponse)
async def list_ma_proximity_states(
    timeframe: str = Query("1d"),
    target: str = Query("ma20"),
    type: InstrumentType | None = Query(None),
    band: float | None = Query(None, description="偏离度绝对值上限 %(|dist| ≤ band)"),
    min_conv: int | None = Query(None, description="最小连续收敛 bar 数"),
    min_angle: float | None = Query(None, description="MA 角度下限(度,正=上涨趋势)"),
    max_angle: float | None = Query(None, description="MA 角度上限(度,负=下跌趋势)"),
    side: str = Query("any", pattern="^(above|below|any)$"),
    order: str = Query("asc", pattern="^(asc|desc)$"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MaProximityResponse:
    if timeframe not in _TIMEFRAMES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"unknown timeframe '{timeframe}' (use one of {sorted(_TIMEFRAMES)})",
        )
    if target not in _TARGETS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"unknown target '{target}' (use one of {sorted(_TARGETS)})",
        )

    rows = await filter_ma_proximity(
        db,
        timeframe=timeframe,
        target=target,
        type=type,
        band=band,
        min_conv=min_conv,
        min_angle=min_angle,
        max_angle=max_angle,
        side=side,
        order=order,
    )

    names = await _name_map(db, current_user.id, rows)
    items = [_item(row, names.get((row.type, row.code), row.code)) for row in rows]
    return MaProximityResponse(
        timeframe=timeframe, target=target, count=len(items), results=items
    )
