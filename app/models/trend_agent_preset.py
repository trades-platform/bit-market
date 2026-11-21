import json
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Float, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from app.core.database import Base


class LenientJSON(TypeDecorator):
    """JSON whose undecodable stored value reads back as ``None`` instead of failing the whole
    query (SQLite keeps JSON as text, so a hand-edited row can hold anything): one corrupt preset
    row is reported as invalid on its own and every other row still loads."""

    impl = JSON
    cache_ok = True

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(Text() if dialect.name == "sqlite" else JSON())

    def process_bind_param(self, value: Any, dialect) -> Any:
        return json.dumps(value) if dialect.name == "sqlite" else value

    def process_result_value(self, value: Any, dialect) -> Any:
        if dialect.name != "sqlite" or not isinstance(value, str):
            return value
        try:
            return json.loads(value)
        except (ValueError, RecursionError):  # RecursionError: absurdly nested stored JSON
            return None


class LenientDateTime(TypeDecorator):
    """A naive-UTC timestamp whose unreadable stored value reads back as ``None`` (SQLite keeps it
    as text; the stock ``DateTime`` raises while materialising the row, failing the whole query).
    Written in SQLAlchemy's own SQLite format, so ordering and existing rows are unchanged."""

    impl = DateTime
    cache_ok = True

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(String(32) if dialect.name == "sqlite" else DateTime())

    def process_bind_param(self, value: Any, dialect) -> Any:
        if dialect.name == "sqlite" and isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M:%S.%f")
        return value

    def process_result_value(self, value: Any, dialect) -> Any:
        if isinstance(value, datetime) or value is None:
            return value
        try:
            return datetime.fromisoformat(value) if isinstance(value, str) else None
        except ValueError:
            return None


class TrendAgentLock(Base):
    """One row (id 1) that every agent-preset read-then-write transaction updates first
    (:func:`app.crud.trend_agent_preset.lock_agent_presets`): on SQLite that takes the database
    write lock, on PostgreSQL this row's lock, held to commit -- so a preset delete/disable and a
    job naming that preset can never both pass their checks."""

    __tablename__ = "trend_agent_locks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    n: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class TrendAgentPreset(Base):
    """A trend agent preset edited on the web (系统管理 → 趋势小结 → Agent 预设).

    The columns are the fields of :class:`app.services.trend_insight.agent.AgentPreset` -- the same
    structure and the same ``validate_preset`` as a preset from ``TREND_AGENT_PRESETS`` (which stays
    read-only and wins an id conflict). A claude seat in ``coordinator``/``roles`` carries the
    ``provider_id`` plus the ``base_url``/``model`` snapshot taken from that ``llm_providers`` row at
    save time; no key is ever stored here. Timestamps are naive UTC (like ``run_requested_at``).
    """

    __tablename__ = "trend_agent_presets"
    __table_args__ = (
        # At most one default preset; the API also clears the others in the same transaction.
        Index("uq_trend_agent_presets_default", "is_default", unique=True,
              sqlite_where=text("is_default = 1"), postgresql_where=text("is_default")),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    restricted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    coordinator: Mapped[Any] = mapped_column(LenientJSON, nullable=False)
    roles: Mapped[Any] = mapped_column(LenientJSON, nullable=False)
    max_rounds: Mapped[int] = mapped_column(Integer, nullable=False)
    turn_timeout: Mapped[float] = mapped_column(Float, nullable=False)
    total_timeout: Mapped[float] = mapped_column(Float, nullable=False)
    summary_timeout: Mapped[float] = mapped_column(Float, nullable=False)
    start_timeout: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(LenientDateTime, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(LenientDateTime, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
