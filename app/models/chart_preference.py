"""Per-user chart preferences, one JSON document per user.

The whole preferences state — default interval chips, indicator
configuration, and chart-wall preferences — is read and written whole and
never queried field-by-field, so a JSON column holds the wire shape
verbatim (the ``ai_conversations`` precedent). ``version`` is a
first-class column so a row's schema generation is inspectable and
migration dispatch never parses JSON in SQL; migrations run server-side
(see ``app/services/chart_prefs``).
"""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ChartPreference(Base):
    __tablename__ = "chart_preferences"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    #: Schema generation of the document; older generations are migrated
    #: forward on read, newer-than-current ones never enter (rejected on
    #: write).
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    #: ``{"intervals": [...], "config": {...}, "gridCols": 0,
    #: "gridInterval": "1d"}`` — verbatim wire shape.
    document: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
