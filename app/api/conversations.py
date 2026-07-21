"""Owner-scoped AI conversation endpoints (list / read / rename+mode / delete)."""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.crud import ai_conversation as conv_crud
from app.models.user import User

router = APIRouter(prefix="/conversations", tags=["conversations"])


class ConversationSummary(BaseModel):
    id: int
    title: str
    mode: Literal["quick", "deep"]
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}


class ConversationDetail(ConversationSummary):
    instrument_ids: list[int] = Field(default_factory=list)
    messages: list[dict] = Field(default_factory=list)
    created_at: datetime | None = None


class ConversationUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    mode: Literal["quick", "deep"] | None = None


@router.get("", response_model=list[ConversationSummary])
async def list_conversations(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[ConversationSummary]:
    rows = await conv_crud.list_conversations(db, user.id)
    return [ConversationSummary.model_validate(r) for r in rows]


@router.get("/{conversation_id}", response_model=ConversationDetail)
async def get_conversation(
    conversation_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ConversationDetail:
    row = await conv_crud.get_conversation(db, user.id, conversation_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return ConversationDetail.model_validate(row)


@router.patch(
    "/{conversation_id}",
    response_model=ConversationDetail,
    dependencies=[Depends(require_write)],
)
async def update_conversation(
    conversation_id: int,
    body: ConversationUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ConversationDetail:
    row = await conv_crud.update_conversation(
        db, user.id, conversation_id, title=body.title, mode=body.mode
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return ConversationDetail.model_validate(row)


@router.delete(
    "/{conversation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_write)],
)
async def delete_conversation(
    conversation_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    removed = await conv_crud.delete_conversation(db, user.id, conversation_id)
    if not removed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
