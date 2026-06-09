from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class LlmProvider(Base):
    """An admin-managed LLM "assistant preset": connection + model + behavior.

    Each row is a complete, ready-to-use configuration. The same provider with
    different models is represented as multiple rows. ``api_key`` stores
    ciphertext (see ``app.core.crypto``); ``key_hint`` is a non-secret masked
    tail shown in the UI so the plaintext key is never returned.
    """

    __tablename__ = "llm_providers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    # Brand/display label (e.g. deepseek, z-ai, claude).
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    # API wire protocol used to call/test the model: "openai" or "anthropic".
    protocol: Mapped[str] = mapped_column(String(16), nullable=False, default="openai")
    base_url: Mapped[str] = mapped_column(String(512), nullable=False)
    # Encrypted at rest; never returned to clients in plaintext.
    api_key: Mapped[str] = mapped_column(Text, nullable=False)
    key_hint: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    temperature: Mapped[float] = mapped_column(Float, nullable=False, default=0.7)
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
