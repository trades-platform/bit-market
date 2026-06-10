"""Registry mapping channel name -> channel instance (mirrors screening registry)."""

from __future__ import annotations

from app.services.scheduler.channels.base import Channel


class ChannelRegistry:
    """Name-keyed registry of notification channels."""

    def __init__(self) -> None:
        self._channels: dict[str, Channel] = {}

    def register(self, channel: Channel) -> Channel:
        name = channel.name
        if name in self._channels:
            raise ValueError(f"channel '{name}' is already registered")
        self._channels[name] = channel
        return channel

    def get(self, name: str) -> Channel:
        try:
            return self._channels[name]
        except KeyError:
            available = ", ".join(sorted(self._channels)) or "(none)"
            raise KeyError(f"unknown channel '{name}' (available: {available})") from None

    def has(self, name: str) -> bool:
        return name in self._channels

    def list_names(self) -> list[str]:
        return sorted(self._channels)


channel_registry = ChannelRegistry()
