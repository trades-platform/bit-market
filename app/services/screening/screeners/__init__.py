"""Built-in screeners. Importing this package registers them."""

from app.services.screening.screeners import boll_percent_b as _boll_percent_b
from app.services.screening.screeners import dual_slope_gate as _dual_slope_gate
from app.services.screening.screeners import ma_angle as _ma_angle
from app.services.screening.screeners import ma_angle_streak as _ma_angle_streak
from app.services.screening.screeners import ma_cross as _ma_cross
from app.services.screening.screeners import momentum as _momentum
from app.services.screening.screeners import price_ma as _price_ma
from app.services.screening.screeners import rs_strength as _rs_strength
from app.services.screening.screeners import rsrs_momentum as _rsrs_momentum
from app.services.screening.screeners import swing as _swing
from app.services.screening.screeners import trend_quadrant as _trend_quadrant

__all__ = [
    "_boll_percent_b",
    "_dual_slope_gate",
    "_ma_angle",
    "_ma_angle_streak",
    "_ma_cross",
    "_momentum",
    "_price_ma",
    "_rs_strength",
    "_rsrs_momentum",
    "_swing",
    "_trend_quadrant",
]
