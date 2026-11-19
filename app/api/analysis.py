"""Instrument trend-analysis endpoint."""

import json
from typing import Any, AsyncIterator, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_db
from app.crud import ai_conversation as conv_crud
from app.crud.ai_settings import get_ai_settings
from app.crud.exceptions import ValidationError
from app.crud.instrument import get_instrument, list_instruments
from app.crud.llm_provider import resolve_provider
from app.models.user import User
from app.services.ai_insight.agent import run_agent
from app.services.ai_insight.cache import MarketDataCache

router = APIRouter(prefix="/analysis", tags=["analysis"])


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
    # When set, append to this existing conversation; otherwise a new one is
    # created. The request ``messages`` are the authoritative thread state.
    conversation_id: int | None = None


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

    messages = [message.model_dump() for message in body.messages]

    # Resolve or create the conversation before opening the stream so failures
    # surface as ordinary HTTP errors and the id is stable for the client.
    if body.conversation_id is not None:
        conversation = await conv_crud.get_conversation(db, user.id, body.conversation_id)
        if conversation is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
            )
        is_new_conversation = False
    else:
        conversation = await conv_crud.create_conversation(
            db,
            user_id=user.id,
            messages=messages,
            instrument_ids=body.instrument_ids,
        )
        is_new_conversation = True

    cache = MarketDataCache()

    async def event_stream() -> AsyncIterator[str]:
        # Let the client capture the conversation id up front (for a new thread).
        yield _sse(
            {
                "event": "conversation",
                "data": {"id": conversation.id, "mode": conversation.mode},
            }
        )
        answer_parts: list[str] = []
        completed = False
        try:
            async for event in run_agent(
                provider=provider,
                owned=owned,
                cache=cache,
                messages=messages,
                max_tool_rounds=settings.max_tool_rounds,
                tool_timeout=float(settings.tool_timeout_seconds),
                max_tokens=settings.max_tokens,
                session=db,
                user_id=user.id,
                max_total_tool_calls=settings.max_total_tool_calls,
                max_codes_across_calls=settings.max_codes_across_calls,
                tool_wall_clock_seconds=float(settings.tool_wall_clock_seconds),
                mode=conversation.mode,
                max_retries=settings.max_retries,
            ):
                if event["event"] == "token":
                    answer_parts.append(str(event["data"].get("text", "")))
                elif event["event"] == "done":
                    completed = True
                elif event["event"] == "error":
                    completed = False
                yield _sse(event)
        finally:
            # Cancel fetches still queued so a finished or dropped stream sends no more requests.
            await cache.aclose()

        # Persist only a completed turn pair; a stream that errored before a
        # final answer leaves the stored thread unchanged.
        answer = "".join(answer_parts).strip()
        if completed and answer:
            await conv_crud.save_thread(
                db, conversation, messages=messages, assistant_answer=answer
            )
        elif is_new_conversation:
            # The first turn produced no answer: drop the empty thread we just
            # created so a failed opener never litters the history.
            await conv_crud.delete_conversation(db, user.id, conversation.id)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
