from datetime import datetime

from sqlalchemy import DateTime, Integer, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AiSettings(Base):
    """Global, single-row operational limits for AI analysis.

    There is at most one row (fixed primary key ``id == 1``). Downstream AI
    features read the effective settings via ``app.crud.ai_settings``; when no
    row exists yet the built-in defaults apply.
    """

    __tablename__ = "ai_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    # Maximum number of tool-calling rounds the agentic loop may take.
    max_tool_rounds: Mapped[int] = mapped_column(Integer, nullable=False)
    # Per-tool execution timeout, in seconds.
    tool_timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    # Maximum number of instruments allowed in a single analysis request.
    max_instruments: Mapped[int] = mapped_column(Integer, nullable=False)
    # Token ceiling for each model reply in the agentic loop.
    max_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("2048")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
