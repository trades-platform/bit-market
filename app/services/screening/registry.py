"""Registry mapping screener names to screener instances."""

from __future__ import annotations

from app.services.screening.screener import Screener


class ScreenerRegistry:
    """Registry of screeners keyed by name."""

    def __init__(self) -> None:
        self._screeners: dict[str, Screener] = {}

    def register(self, screener: Screener) -> Screener:
        self._screeners[screener.name] = screener
        return screener

    def get(self, name: str) -> Screener:
        if name not in self._screeners:
            raise KeyError(
                f"Screener '{name}' not found. Available: {self.list_names()}"
            )
        return self._screeners[name]

    def has(self, name: str) -> bool:
        return name in self._screeners

    def list_names(self) -> list[str]:
        return sorted(self._screeners)


# Process-wide registry; built-in screeners register on import.
registry = ScreenerRegistry()
