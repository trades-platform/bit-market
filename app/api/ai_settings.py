"""Global AI analysis settings endpoints."""

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.crud import ai_settings as settings_crud
from app.models.user import User

router = APIRouter(prefix="/ai-settings", tags=["ai-settings"])


class AiSettingsResponse(BaseModel):
    max_tool_rounds: int
    tool_timeout_seconds: int
    max_instruments: int
    max_tokens: int
    max_total_tool_calls: int
    max_codes_across_calls: int
    tool_wall_clock_seconds: int
    max_retries: int
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}


class AiSettingsUpdate(BaseModel):
    max_tool_rounds: int | None = Field(default=None, ge=1, le=50)
    tool_timeout_seconds: int | None = Field(default=None, ge=1, le=300)
    max_instruments: int | None = Field(default=None, ge=1, le=200)
    max_tokens: int | None = Field(default=None, ge=256, le=32768)
    max_total_tool_calls: int | None = Field(default=None, ge=1, le=500)
    max_codes_across_calls: int | None = Field(default=None, ge=1, le=20000)
    tool_wall_clock_seconds: int | None = Field(default=None, ge=1, le=1800)
    max_retries: int | None = Field(default=None, ge=0, le=10)


@router.get("", response_model=AiSettingsResponse)
async def read_ai_settings(
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> AiSettingsResponse:
    settings = await settings_crud.get_ai_settings(session)
    return AiSettingsResponse.model_validate(settings)


@router.put(
    "",
    response_model=AiSettingsResponse,
    dependencies=[Depends(require_write)],
)
async def write_ai_settings(
    payload: AiSettingsUpdate,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> AiSettingsResponse:
    settings = await settings_crud.update_ai_settings(
        session,
        max_tool_rounds=payload.max_tool_rounds,
        tool_timeout_seconds=payload.tool_timeout_seconds,
        max_instruments=payload.max_instruments,
        max_tokens=payload.max_tokens,
        max_total_tool_calls=payload.max_total_tool_calls,
        max_codes_across_calls=payload.max_codes_across_calls,
        tool_wall_clock_seconds=payload.tool_wall_clock_seconds,
        max_retries=payload.max_retries,
    )
    return AiSettingsResponse.model_validate(settings)
