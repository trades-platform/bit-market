"""Instrument trend-analysis endpoint."""

import json
from typing import Any, AsyncIterator, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_db
from app.crud.ai_settings import get_ai_settings
from app.crud.exceptions import ValidationError
from app.crud.instrument import get_instrument, list_instruments
from app.crud.llm_provider import resolve_provider
from app.models.instrument import InstrumentType
from app.models.user import User
from app.services.ai_insight.agent import run_agent
from app.services.ai_insight.cache import MarketDataCache
from app.services.analysis import AnalysisService

router = APIRouter(prefix="/analysis", tags=["analysis"])

_service = AnalysisService()


class AnalysisRequest(BaseModel):
    group_ids: list[int] = Field(default_factory=list)
    # When set, analyse every instrument of this type (including ungrouped ones)
    # instead of resolving from ``group_ids``.
    instrument_type: InstrumentType | None = None

    @model_validator(mode="after")
    def _require_scope(self) -> "AnalysisRequest":
        if self.instrument_type is None and not self.group_ids:
            raise ValueError("Provide group_ids or instrument_type")
        return self


class AnalysisResultResponse(BaseModel):
    code: str
    name: str
    short_score: float
    long_score: float
    group: int
    snapshot: dict[str, Any]


class AnalysisRunResponse(BaseModel):
    results: list[AnalysisResultResponse]
    skipped: list[str]


@router.post("/run", response_model=AnalysisRunResponse)
async def run_analysis(
    body: AnalysisRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        run = await _service.run(
            db,
            user.id,
            body.group_ids,
            body.instrument_type,
        )
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    return run


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)


class AiAnalysisRequest(BaseModel):
    # Optional explicit scope. When empty, every instrument the user owns is in
    # scope (capped by ``max_instruments``) and the model picks the relevant
    # ones from the conversation.
    instrument_ids: list[int] = Field(default_factory=list)
    messages: list[ChatMessage] = Field(default_factory=list)
    provider_id: int | None = None


def _sse(event: dict[str, Any]) -> str:
    payload = json.dumps(event["data"], ensure_ascii=False)
    return f"event: {event['event']}\ndata: {payload}\n\n"


@router.post("/ai")
async def ai_analysis(
    body: AiAnalysisRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # Validate everything before opening the stream so failures surface as
    # ordinary HTTP errors rather than mid-stream events.
    try:
        provider = await resolve_provider(db, body.provider_id)
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    settings = await get_ai_settings(db)
    owned: dict[str, str] = {}
    if body.instrument_ids:
        # Explicit selection: resolve the given ids, keeping only the caller's own.
        for instrument_id in body.instrument_ids:
            instrument = await get_instrument(db, user.id, instrument_id)
            if instrument is not None and instrument.code not in owned:
                owned[instrument.code] = instrument.name
            if len(owned) >= settings.max_instruments:
                break
    else:
        # No selection: scope to every instrument the user owns.
        for instrument in await list_instruments(db, user.id):
            if instrument.code not in owned:
                owned[instrument.code] = instrument.name
            if len(owned) >= settings.max_instruments:
                break
    if not owned:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="You have no instruments to analyze; add some first.",
        )

    cache = MarketDataCache()
    messages = [message.model_dump() for message in body.messages]

    async def event_stream() -> AsyncIterator[str]:
        async for event in run_agent(
            provider=provider,
            owned=owned,
            cache=cache,
            messages=messages,
            max_tool_rounds=settings.max_tool_rounds,
            tool_timeout=float(settings.tool_timeout_seconds),
            max_tokens=settings.max_tokens,
        ):
            yield _sse(event)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
