"""Notification-channel abstractions for the scheduler.

A job's ``payload`` (emitted only when its condition is met) is fanned out to the
channels named on the job row. Channels are looked up in a registry that mirrors
the screening registry, so new channels are added by writing a module and
registering it -- no dispatch code changes required. Delivery is best-effort and
isolated per channel: one channel raising never stops the others.
"""

from app.services.scheduler.channels.base import Channel, ChannelContext
from app.services.scheduler.channels.dispatch import dispatch, dispatch_isolated
from app.services.scheduler.channels.registry import channel_registry


def bootstrap_channels() -> None:
    """Ensure built-in channels are registered (import side effect)."""
    from app.services.scheduler.channels import db as _db  # noqa: F401
    from app.services.scheduler.channels import email as _email  # noqa: F401
    from app.services.scheduler.channels import log as _log  # noqa: F401


__all__ = [
    "Channel",
    "ChannelContext",
    "channel_registry",
    "dispatch",
    "dispatch_isolated",
    "bootstrap_channels",
]
