"""Futures sync API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.models.user import User
from app.services.futures import SyncResult, sync_futures

router = APIRouter(prefix="/futures", tags=["futures"])


@router.post(
    "/sync",
    response_model=SyncResult,
    dependencies=[Depends(require_write)],
)
async def post_sync(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Sync futures contracts from nanhua backend into instruments table."""
    try:
        return await sync_futures(db, user.id)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        )
