"""User-owned screening presets.

A preset is a named, per-user snapshot of a screening page's filter conditions
(the ``conditions`` array the frontend condition builder produces). Presets are
scoped to one of the screening pages (``stock`` / ``futures`` / ``etf`` /
``sector``) so the same name can exist independently on each page. The condition
shape is stored opaquely as JSON; the catalog-aware reconciliation happens
client-side when a preset is applied.
"""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ScreenPreset(Base):
    __tablename__ = "screen_presets"
    __table_args__ = (
        UniqueConstraint("user_id", "page", "name", name="uq_screen_presets_user_page_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # Screening page this preset belongs to: "stock" | "futures" | "etf" | "sector".
    page: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # The opaque condition-builder snapshot (a list of conditions).
    conditions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
