"""Sector board (板块) sync API endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.models.user import User
from app.services.sector_sync import SectorSyncResult, sync_sectors

router = APIRouter(prefix="/sector", tags=["sector"])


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
