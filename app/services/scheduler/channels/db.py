"""``db`` channel: append the payload to the in-app alert feed."""

from __future__ import annotations

from typing import Any

from app.models.scheduled_job import Alert
from app.services.scheduler.channels.base import ChannelContext
from app.services.scheduler.channels.registry import channel_registry


class DbChannel:
    name = "db"

    async def send(self, payload: dict[str, Any], ctx: ChannelContext) -> None:
        # Stored as received. The runner stamps the job's identity onto every
        # dispatched payload, so the alert is already self-describing and stays
        # so after its job row is deleted (job_id -> NULL).
        # Enlist in the runner's transaction; the runner commits once afterwards.
        ctx.db.add(Alert(job_id=ctx.job_id, payload=payload))
        await ctx.db.flush()


channel_registry.register(DbChannel())
