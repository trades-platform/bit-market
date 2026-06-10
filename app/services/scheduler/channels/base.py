"""Channel protocol and the context handed to channels on dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings


@dataclass
class ChannelContext:
    """Everything a channel needs to deliver one payload.

    ``db`` is the runner's open session (channels enlist in the same transaction
    the runner commits). ``job_params`` lets a channel read job-level overrides
    such as per-job email recipients.
    """

    db: AsyncSession
    settings: Settings
    job_id: int | None
    job_name: str
    job_display_name: str
    job_params: dict[str, Any]


@runtime_checkable
class Channel(Protocol):
    """A notification sink. ``name`` is its registry key."""

    name: str

    async def send(self, payload: dict[str, Any], ctx: ChannelContext) -> None: ...
