"""Read/write API for relative-strength benchmarks and the per-instrument mapping.

Three authenticated endpoints (async ORM, unlike the sync sqlite3 leaf the
chart payload path uses — SQLite itself is the consistency arbiter):

- ``GET /rs-benchmarks`` — the catalogue for the chart's benchmark selector.
- ``GET /relative-strength/{type}/{code}`` — an instrument's mapping with the
  default flag; read-only and non-materializing.
- ``PUT /relative-strength/{type}/{code}/default`` — set the instrument's
  persistent default benchmark (creates the mapping row if absent; exactly
  one default is DB-enforced by the partial unique index).
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.instrument import InstrumentType
from app.models.relative_strength_map import RelativeStrengthMap
from app.models.rs_benchmark import RsBenchmark
from app.models.user import User

router = APIRouter(tags=["relative-strength"])


class RsBenchmarkItem(BaseModel):
    code: str
    name: str
    market: str
    enabled: bool
    sort_order: int


class RsMappingItem(BaseModel):
    code: str
    name: str
    is_default: bool


class RsDefaultBody(BaseModel):
    benchmark: str


@router.get("/rs-benchmarks", response_model=list[RsBenchmarkItem])
async def list_rs_benchmarks(
    _current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[RsBenchmarkItem]:
    rows = (
        await db.execute(select(RsBenchmark).order_by(RsBenchmark.sort_order))
    ).scalars().all()
    return [
        RsBenchmarkItem(
            code=row.code,
            name=row.name,
            market=row.market,
            enabled=bool(row.enabled),
            sort_order=row.sort_order,
        )
        for row in rows
    ]


async def _require_rs_domain_type(type: InstrumentType) -> None:
    # RS serves every instrument family in its domain: A-share equities,
    # CN ETFs (an ETF vs its parent index is premium/discount — a meaningful
    # RS), 板块 (board vs market index = rotation strength), futures
    # varieties (variety vs the commodity complex = rotation; stock-index
    # futures vs the parent = basis), and HK/US equities (vs their own
    # markets' index families).
    if type not in (
        InstrumentType.CN_STOCK,
        InstrumentType.ETF,
        InstrumentType.SECTOR,
        InstrumentType.FUTURES,
        InstrumentType.HK_STOCK,
        InstrumentType.US_STOCK,
    ):
        raise HTTPException(
            status_code=422,
            detail="relative strength supports cn_stock/etf/sector/futures/hk_stock/us_stock only",
        )


@router.get("/relative-strength/{type}/{code}", response_model=list[RsMappingItem])
async def get_relative_strength_mapping(
    type: InstrumentType,
    code: str,
    _current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[RsMappingItem]:
    """A stock's mapped benchmarks with the default flag; creates nothing."""
    names = {
        str(row.code): str(row.name or row.code)
        for row in (await db.execute(select(RsBenchmark))).scalars()
    }
    rows = (
        await db.execute(
            select(RelativeStrengthMap)
            .where(
                RelativeStrengthMap.type == type.value,
                RelativeStrengthMap.code == code,
            )
            .order_by(RelativeStrengthMap.benchmark_code)
        )
    ).scalars().all()
    return [
        RsMappingItem(
            code=row.benchmark_code,
            name=names.get(row.benchmark_code, row.benchmark_code),
            is_default=bool(row.is_default),
        )
        for row in rows
    ]


@router.put("/relative-strength/{type}/{code}/default", response_model=RsMappingItem)
async def set_default_benchmark(
    type: InstrumentType,
    code: str,
    body: RsDefaultBody,
    _current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RsMappingItem:
    """Persist the stock's default benchmark; survives restarts and seeding."""
    await _require_rs_domain_type(type)
    bench = (
        await db.execute(
            select(RsBenchmark).where(RsBenchmark.code == body.benchmark)
        )
    ).scalar_one_or_none()
    if bench is None or not bench.enabled:
        raise HTTPException(
            status_code=422,
            detail=f"benchmark '{body.benchmark}' is unknown or disabled",
        )

    # Clear the old flag first so the partial unique index (one default per
    # stock) can never be violated mid-transaction, then upsert the new row.
    await db.execute(
        update(RelativeStrengthMap)
        .where(
            RelativeStrengthMap.type == type.value,
            RelativeStrengthMap.code == code,
            RelativeStrengthMap.is_default.is_(True),
        )
        .values(is_default=False)
    )
    row = (
        await db.execute(
            select(RelativeStrengthMap).where(
                RelativeStrengthMap.type == type.value,
                RelativeStrengthMap.code == code,
                RelativeStrengthMap.benchmark_code == bench.code,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = RelativeStrengthMap(
            type=type.value, code=code, benchmark_code=bench.code, is_default=True
        )
        db.add(row)
    else:
        row.is_default = True
    try:
        await db.commit()
    except IntegrityError:
        # Two concurrent default-set requests for the same stock: the partial
        # unique index let one win; report it as a conflict rather than a 500
        # (the stored state is consistent either way — exactly one default).
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="concurrent default update for this stock, retry",
        )

    return RsMappingItem(code=bench.code, name=bench.name, is_default=True)
