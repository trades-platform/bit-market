"""``db`` channel: append the payload to the in-app alert feed."""

from __future__ import annotations

from typing import Any

from app.models.scheduled_job import Alert
from app.services.scheduler.channels.base import ChannelContext
from app.services.scheduler.channels.registry import channel_registry


class DbChannel:
    name = "db"

    async def send(self, payload: dict[str, Any], ctx: ChannelContext) -> None:
        # Persist the job identity alongside the payload so the alert stays
        # self-describing even after its job row is deleted (job_id -> NULL). A
        # fresh dict avoids mutating the payload other channels also receive.
        enriched = {
            "job_name": ctx.job_name,
            "job_display_name": ctx.job_display_name,
            **payload,
        }
        # Enlist in the runner's transaction; the runner commits once afterwards.
        ctx.db.add(Alert(job_id=ctx.job_id, payload=enriched))
        await ctx.db.flush()


channel_registry.register(DbChannel())
