"""CRUD and effective-settings accessor for global AI analysis settings."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai_settings import AiSettings

# The single settings row always uses this fixed primary key.
SETTINGS_ID = 1

# Built-in defaults applied when no settings row has been saved yet.
DEFAULT_MAX_TOOL_ROUNDS = 12
DEFAULT_TOOL_TIMEOUT_SECONDS = 20
DEFAULT_MAX_INSTRUMENTS = 25
DEFAULT_MAX_TOKENS = 4096
DEFAULT_MAX_TOTAL_TOOL_CALLS = 40
DEFAULT_MAX_CODES_ACROSS_CALLS = 500
DEFAULT_TOOL_WALL_CLOCK_SECONDS = 150
DEFAULT_MAX_RETRIES = 6


@dataclass(frozen=True)
class AiSettingsValues:
    """Effective AI analysis settings, readable uniformly whether the values
    come from a persisted row or the built-in defaults."""

    max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS
    tool_timeout_seconds: int = DEFAULT_TOOL_TIMEOUT_SECONDS
    max_instruments: int = DEFAULT_MAX_INSTRUMENTS
    max_tokens: int = DEFAULT_MAX_TOKENS
    max_total_tool_calls: int = DEFAULT_MAX_TOTAL_TOOL_CALLS
    max_codes_across_calls: int = DEFAULT_MAX_CODES_ACROSS_CALLS
    tool_wall_clock_seconds: int = DEFAULT_TOOL_WALL_CLOCK_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES


async def get_ai_settings(session: AsyncSession) -> AiSettings | AiSettingsValues:
    """Return the persisted settings row, or the built-in defaults when none
    has been saved yet. The returned object always exposes ``max_tool_rounds``,
    ``tool_timeout_seconds`` and ``max_instruments``."""
    row = await session.get(AiSettings, SETTINGS_ID)
    if row is not None:
        return row
    return AiSettingsValues()


async def update_ai_settings(
    session: AsyncSession,
    *,
    max_tool_rounds: int | None = None,
    tool_timeout_seconds: int | None = None,
    max_instruments: int | None = None,
    max_tokens: int | None = None,
    max_total_tool_calls: int | None = None,
    max_codes_across_calls: int | None = None,
    tool_wall_clock_seconds: int | None = None,
    max_retries: int | None = None,
) -> AiSettings:
    """Upsert the singleton settings row, applying any provided fields."""
    row = await session.get(AiSettings, SETTINGS_ID)
    if row is None:
        row = AiSettings(
            id=SETTINGS_ID,
            max_tool_rounds=DEFAULT_MAX_TOOL_ROUNDS,
            tool_timeout_seconds=DEFAULT_TOOL_TIMEOUT_SECONDS,
            max_instruments=DEFAULT_MAX_INSTRUMENTS,
            max_tokens=DEFAULT_MAX_TOKENS,
            max_total_tool_calls=DEFAULT_MAX_TOTAL_TOOL_CALLS,
            max_codes_across_calls=DEFAULT_MAX_CODES_ACROSS_CALLS,
            tool_wall_clock_seconds=DEFAULT_TOOL_WALL_CLOCK_SECONDS,
            max_retries=DEFAULT_MAX_RETRIES,
        )
        session.add(row)

    if max_tool_rounds is not None:
        row.max_tool_rounds = max_tool_rounds
    if tool_timeout_seconds is not None:
        row.tool_timeout_seconds = tool_timeout_seconds
    if max_instruments is not None:
        row.max_instruments = max_instruments
    if max_tokens is not None:
        row.max_tokens = max_tokens
    if max_total_tool_calls is not None:
        row.max_total_tool_calls = max_total_tool_calls
    if max_codes_across_calls is not None:
        row.max_codes_across_calls = max_codes_across_calls
    if tool_wall_clock_seconds is not None:
        row.tool_wall_clock_seconds = tool_wall_clock_seconds
    if max_retries is not None:
        row.max_retries = max_retries

    await session.commit()
    await session.refresh(row)
    return row
