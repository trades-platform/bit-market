"""Built-in scheduler jobs. Importing this package registers them.

Both the scheduler process and the web app call :func:`bootstrap_jobs` so the
registry is populated regardless of which process is running (job functions
register as a side effect of importing their modules).
"""

from app.services.scheduler.jobs import boll_band_touch as _boll_band_touch  # noqa: F401
from app.services.scheduler.jobs import cache_a_share_klines as _cache_a_share_klines  # noqa: F401
from app.services.scheduler.jobs import daily_indicators_scan as _daily_indicators_scan  # noqa: F401
from app.services.scheduler.jobs import ma_cross_candle as _ma_cross_candle  # noqa: F401
from app.services.scheduler.jobs import ma_cross_streak as _ma_cross_streak  # noqa: F401
from app.services.scheduler.jobs import ma_proximity_scan as _ma_proximity_scan  # noqa: F401
from app.services.scheduler.jobs import ma_streak as _ma_streak  # noqa: F401
from app.services.scheduler.jobs import trend_insight as _trend_insight  # noqa: F401
from app.services.scheduler.jobs import trend_streak_scan as _trend_streak_scan  # noqa: F401


def bootstrap_jobs() -> None:
    """Ensure built-in job functions are registered.

    Registration happens as an import side effect of this package; this function
    gives callers an explicit, intention-revealing entry point to trigger it.
    """
    return


__all__ = ["bootstrap_jobs"]
