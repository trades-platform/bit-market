"""Built-in screeners. Importing this package registers them."""

from app.services.screening.screeners import boll_percent_b as _boll_percent_b  # noqa: F401
from app.services.screening.screeners import ma_angle as _ma_angle  # noqa: F401
from app.services.screening.screeners import ma_angle_streak as _ma_angle_streak  # noqa: F401
from app.services.screening.screeners import ma_cross as _ma_cross  # noqa: F401
from app.services.screening.screeners import momentum as _momentum  # noqa: F401
from app.services.screening.screeners import price_ma as _price_ma  # noqa: F401
from app.services.screening.screeners import rs_strength as _rs_strength  # noqa: F401
from app.services.screening.screeners import swing as _swing  # noqa: F401
from app.services.screening.screeners import trend_quadrant as _trend_quadrant  # noqa: F401

__all__ = [
    "_boll_percent_b",
    "_ma_angle",
    "_ma_angle_streak",
    "_ma_cross",
    "_momentum",
    "_price_ma",
    "_rs_strength",
    "_swing",
    "_trend_quadrant",
]
