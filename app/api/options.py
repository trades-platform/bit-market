"""CN ETF option sync + option-chain API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.models.user import User
from app.services.options import OptionChain, SyncResult, build_chain, sync_options

router = APIRouter(prefix="/options", tags=["options"])


@router.post(
    "/sync",
    response_model=SyncResult,
    dependencies=[Depends(require_write)],
)
async def post_sync(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Sync ETF option contracts from the starshine backend into instruments."""
    try:
        return await sync_options(db, user.id)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        )


@router.get("/chain", response_model=OptionChain)
async def get_chain(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Return the persisted option chain grouped by underlying/month/call-put."""
    return await build_chain(db, user.id)
