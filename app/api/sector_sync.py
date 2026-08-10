"""Sector board (板块) sync + listing API."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.crud import group as group_crud
from app.models.instrument import InstrumentType
from app.models.user import User
from app.services.sector_sync import LABEL_TO_DOMAIN, SectorSyncResult, sync_sectors

router = APIRouter(prefix="/sector", tags=["sector"])

#: Sector domain → the category-group label used at sync time.
#:
#: Reversed from the sync's own mapping so the two cannot drift: the sync records
#: the domain on each board, and this endpoint looks a category's group back up
#: by the same label the sync named it with.
_DOMAIN_TO_LABEL: dict[str, str] = {
    domain: label for label, domain in LABEL_TO_DOMAIN.items()
}


class SectorBoardItem(BaseModel):
    code: str
    name: str
    weight: float | None = None


class SectorBoardsResponse(BaseModel):
    category: str
    boards: list[SectorBoardItem]


@router.post(
    "/sync",
    response_model=SectorSyncResult,
    dependencies=[Depends(require_write)],
)
async def post_sync(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Sync 行业/概念/策略/申万 板块 from tdx into sector instruments.

    Each board is upserted as a ``sector`` instrument (numeric code as the DB
    key, name as the visible identifier) and auto-assigned to its tdx-category
    group (行业 / 概念 / 策略 / 申万一级 / 申万二级 / 申万三级).
    """
    try:
        return await sync_sectors(db, user.id)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        )


@router.get("/boards", response_model=SectorBoardsResponse)
async def list_sector_boards(
    category: str = Query("cn_industry", description="Sector domain (cn_industry … cn_sw_l3)"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> SectorBoardsResponse:
    """List sector boards for a category from the DB (synced via 同步板块).

    Reads the ``sector`` instruments that were synced from tdx and grouped by
    category. If the user hasn't synced yet (or the category has no group), the
    board list is empty.
    """
    label = _DOMAIN_TO_LABEL.get(category)
    if label is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"unsupported category '{category}'",
        )
    group = await group_crud.get_group_by_name(db, user.id, InstrumentType.SECTOR, label)
    if group is None:
        return SectorBoardsResponse(category=category, boards=[])
    instruments = await group_crud.list_group_instruments(db, group)
    return SectorBoardsResponse(
        category=category,
        boards=[SectorBoardItem(code=inst.code, name=inst.name) for inst in instruments],
    )
