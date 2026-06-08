"""Built-in screeners. Importing this package registers them."""

from app.services.screening.screeners import ma_cross as _ma_cross  # noqa: F401

__all__ = ["_ma_cross"]
