"""Persisted, owner-scoped AI analysis conversations.

A conversation stores one analysis thread as a single JSON ``messages`` block
(list of ``{role, content}``) plus lightweight metadata: a title, the instrument
scope it started with, and a review ``mode`` (``quick`` | ``deep``). The message
thread is read and written whole and never queried per-message, so a JSON column
mirrors the ``screen_presets.conditions`` pattern and avoids a child table.
"""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AiConversation(Base):
    __tablename__ = "ai_conversations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # Short label, auto-derived from the first user turn when not set explicitly.
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # The instrument scope the thread was started with (list of instrument ids).
    instrument_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # The full thread: a list of {"role": "user"|"assistant", "content": str}.
    messages: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Review mode consumed by the analysis graph: "quick" | "deep".
    mode: Mapped[str] = mapped_column(
        String(8), nullable=False, server_default=text("'quick'"), default="quick"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
