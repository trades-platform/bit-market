from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.instrument import InstrumentResponse
from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.crud import holding as holding_crud
from app.crud.exceptions import ConflictError
from app.models.user import User

router = APIRouter(prefix="/holdings", tags=["holdings"])


class HoldingAdd(BaseModel):
    instrument_id: int


@router.get("", response_model=list[InstrumentResponse])
async def list_holdings(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await holding_crud.list_holdings(db, user.id)


@router.post(
    "",
    response_model=InstrumentResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_write)],
)
async def add_holding(
    body: HoldingAdd,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        instrument = await holding_crud.add_holding(db, user.id, body.instrument_id)
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Instrument not found"
        )
    return instrument


@router.delete(
    "/{instrument_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_write)],
)
async def remove_holding(
    instrument_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    removed = await holding_crud.remove_holding(db, user.id, instrument_id)
    if not removed:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Holding not found"
        )
