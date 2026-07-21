"""CRUD for owner-scoped AI analysis conversations.

Every read/write is filtered by ``user_id`` so a conversation is only ever
visible to its owner; callers treat a missing/foreign row as "not found".
"""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai_conversation import AiConversation

_VALID_MODES = ("quick", "deep")
_TITLE_MAX = 255


def _derive_title(messages: list[dict], fallback: str = "新对话") -> str:
    """Use the first user turn as the title (trimmed), else a fallback."""
    for msg in messages:
        if msg.get("role") == "user":
            content = (msg.get("content") or "").strip()
            if content:
                return content[:_TITLE_MAX]
    return fallback


async def create_conversation(
    session: AsyncSession,
    *,
    user_id: int,
    messages: list[dict] | None = None,
    instrument_ids: list[int] | None = None,
    mode: str = "quick",
    title: str | None = None,
) -> AiConversation:
    """Create a conversation for ``user_id`` and return it (committed)."""
    msgs = messages or []
    row = AiConversation(
        user_id=user_id,
        title=(title or _derive_title(msgs)),
        instrument_ids=instrument_ids or [],
        messages=msgs,
        mode=mode if mode in _VALID_MODES else "quick",
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def get_conversation(
    session: AsyncSession, user_id: int, conversation_id: int
) -> AiConversation | None:
    """Return the caller's conversation, or None if missing / not owned."""
    row = await session.get(AiConversation, conversation_id)
    if row is None or row.user_id != user_id:
        return None
    return row


async def list_conversations(
    session: AsyncSession, user_id: int
) -> list[AiConversation]:
    """Return the caller's conversations, most-recently-updated first."""
    result = await session.execute(
        select(AiConversation)
        .where(AiConversation.user_id == user_id)
        .order_by(AiConversation.updated_at.desc(), AiConversation.id.desc())
    )
    return list(result.scalars().all())


async def update_conversation(
    session: AsyncSession,
    user_id: int,
    conversation_id: int,
    *,
    title: str | None = None,
    mode: str | None = None,
) -> AiConversation | None:
    """Update a conversation's title and/or mode; None if missing / not owned."""
    row = await get_conversation(session, user_id, conversation_id)
    if row is None:
        return None
    if title is not None:
        row.title = title[:_TITLE_MAX]
    if mode is not None and mode in _VALID_MODES:
        row.mode = mode
    await session.commit()
    await session.refresh(row)
    return row


async def delete_conversation(
    session: AsyncSession, user_id: int, conversation_id: int
) -> bool:
    """Delete the caller's conversation; return True when a row was removed."""
    result = await session.execute(
        delete(AiConversation).where(
            AiConversation.id == conversation_id,
            AiConversation.user_id == user_id,
        )
    )
    await session.commit()
    return result.rowcount > 0


async def save_thread(
    session: AsyncSession,
    conversation: AiConversation,
    *,
    messages: list[dict],
    assistant_answer: str,
) -> AiConversation:
    """Persist the completed thread: the request messages plus the assistant
    answer. Bumps ``updated_at`` via the ORM ``onupdate`` hook."""
    conversation.messages = [*messages, {"role": "assistant", "content": assistant_answer}]
    if not conversation.title:
        conversation.title = _derive_title(conversation.messages)
    await session.commit()
    await session.refresh(conversation)
    return conversation
