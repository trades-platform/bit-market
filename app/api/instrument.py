from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.crud import instrument as instrument_crud
from app.crud.exceptions import ConflictError
from app.models.instrument import InstrumentType
from app.models.user import User

router = APIRouter(prefix="/instruments", tags=["instruments"])


class InstrumentCreate(BaseModel):
    type: InstrumentType
    code: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=255)


class InstrumentUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class InstrumentResponse(BaseModel):
    id: int
    type: InstrumentType
    code: str
    name: str

    model_config = {"from_attributes": True}


@router.post(
    "",
    response_model=InstrumentResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_write)],
)
async def create_instrument(
    body: InstrumentCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        return await instrument_crud.create_instrument(
            db, user.id, body.type, body.code, body.name
        )
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("", response_model=list[InstrumentResponse])
async def list_instruments(
    type: InstrumentType | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await instrument_crud.list_instruments(db, user.id, type)


@router.get("/{instrument_id}", response_model=InstrumentResponse)
async def get_instrument(
    instrument_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    instrument = await instrument_crud.get_instrument(db, user.id, instrument_id)
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Instrument not found"
        )
    return instrument


@router.put(
    "/{instrument_id}",
    response_model=InstrumentResponse,
    dependencies=[Depends(require_write)],
)
async def update_instrument(
    instrument_id: int,
    body: InstrumentUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    instrument = await instrument_crud.get_instrument(db, user.id, instrument_id)
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Instrument not found"
        )
    return await instrument_crud.update_instrument(db, instrument, name=body.name)


@router.delete(
    "/{instrument_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_write)],
)
async def delete_instrument(
    instrument_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    instrument = await instrument_crud.get_instrument(db, user.id, instrument_id)
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Instrument not found"
        )
    await instrument_crud.delete_instrument(db, instrument)
