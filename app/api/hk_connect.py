"""HK Stock-Connect (港股通) sync API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.models.user import User
from app.services.hk_connect import HkConnectSyncResult, sync_hk_connect

router = APIRouter(prefix="/hk-connect", tags=["hk-connect"])


@router.post(
    "/sync",
    response_model=HkConnectSyncResult,
    dependencies=[Depends(require_write)],
)
async def post_sync(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Sync 港股通 constituents from the baidu backend into hk_stock instruments."""
    try:
        return await sync_hk_connect(db, user.id)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        )
