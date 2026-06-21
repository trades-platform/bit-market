from dataclasses import asdict
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.instrument import InstrumentResponse
from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.crud import group as group_crud
from app.crud.exceptions import ConflictError, ValidationError
from app.models.instrument import InstrumentType
from app.models.user import User

router = APIRouter(prefix="/groups", tags=["groups"])


class GroupCreate(BaseModel):
    type: InstrumentType
    name: str = Field(min_length=1, max_length=255)


class GroupResponse(BaseModel):
    id: int
    type: InstrumentType
    name: str

    model_config = {"from_attributes": True}


class GroupMemberAdd(BaseModel):
    instrument_id: int


class GroupBatchMemberAdd(BaseModel):
    code: str = Field(min_length=1, max_length=32)
    name: str | None = Field(default=None, max_length=255)


class GroupBatchAssignRequest(BaseModel):
    instrument_type: InstrumentType
    items: list[GroupBatchMemberAdd] = Field(min_length=1)


class GroupBatchAssignItemResponse(BaseModel):
    code: str
    name: str
    status: Literal["linked", "created_linked", "already_linked", "failed"]
    instrument_id: int | None = None
    error: str | None = None


class GroupBatchAssignSummaryResponse(BaseModel):
    total: int
    linked: int
    created_linked: int
    already_linked: int
    failed: int


class GroupBatchAssignResponse(BaseModel):
    group: GroupResponse
    summary: GroupBatchAssignSummaryResponse
    items: list[GroupBatchAssignItemResponse]


async def _get_owned_group(db: AsyncSession, user: User, group_id: int):
    group = await group_crud.get_group(db, user.id, group_id)
    if group is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Group not found"
        )
    return group


@router.post(
    "",
    response_model=GroupResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_write)],
)
async def create_group(
    body: GroupCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        return await group_crud.create_group(db, user.id, body.name, body.type)
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("", response_model=list[GroupResponse])
async def list_groups(
    type: InstrumentType | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await group_crud.list_groups(db, user.id, type)


@router.get("/memberships", response_model=dict[int, list[int]])
async def list_memberships(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[int, list[int]]:
    """Map each group id to its member instrument ids, in one query.

    Compact shape (``{group_id: [instrument_id, ...]}``) so the field names are
    never repeated per link; lets the client build its membership map without a
    per-group fan-out. The payload is integer-only and gzips well even when a
    market (e.g. A-shares) has thousands of instruments.
    """
    pairs = await group_crud.list_memberships(db, user.id)
    grouped: dict[int, list[int]] = {}
    for group_id, instrument_id in pairs:
        grouped.setdefault(group_id, []).append(instrument_id)
    return grouped


@router.delete(
    "/{group_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_write)],
)
async def delete_group(
    group_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, user, group_id)
    await group_crud.delete_group(db, group)


@router.get("/{group_id}/instruments", response_model=list[InstrumentResponse])
async def list_group_instruments(
    group_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, user, group_id)
    return await group_crud.list_group_instruments(db, group)


@router.post(
    "/{group_id}/instruments",
    response_model=InstrumentResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_write)],
)
async def add_instrument_to_group(
    group_id: int,
    body: GroupMemberAdd,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, user, group_id)
    try:
        instrument = await group_crud.add_instrument_to_group(
            db, user.id, group, body.instrument_id
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        )
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Instrument not found"
        )
    return instrument


@router.post(
    "/{group_id}/instruments/batch",
    response_model=GroupBatchAssignResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_write)],
)
async def batch_add_instruments_to_group(
    group_id: int,
    body: GroupBatchAssignRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> GroupBatchAssignResponse:
    group = await _get_owned_group(db, user, group_id)
    if group.type != body.instrument_type:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"instrument_type '{body.instrument_type.value}' does not match "
                f"group type '{getattr(group.type, 'value', group.type)}'"
            ),
        )

    summary, results = await group_crud.batch_add_instruments_to_group(
        db,
        user.id,
        group,
        body.instrument_type,
        [(item.code, item.name) for item in body.items],
    )
    return GroupBatchAssignResponse(
        group=GroupResponse.model_validate(group),
        summary=GroupBatchAssignSummaryResponse(**asdict(summary)),
        items=[GroupBatchAssignItemResponse(**asdict(item)) for item in results],
    )


@router.delete(
    "/{group_id}/instruments/{instrument_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_write)],
)
async def remove_instrument_from_group(
    group_id: int,
    instrument_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    group = await _get_owned_group(db, user, group_id)
    removed = await group_crud.remove_instrument_from_group(db, group, instrument_id)
    if not removed:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Instrument not in group"
        )
