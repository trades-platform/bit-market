"""Trend-scoring helpers shared by the AI-insight tools.

The dual-frequency quadrant analysis that used to live here has moved into the
screening framework as the ``trend_quadrant`` screener. The scoring primitives
(:func:`ma_angles`, :func:`blend`, :func:`classify`) remain because the
AI-insight tools depend on them.
"""

from app.services.analysis.scoring import blend, classify, ma_angles

__all__ = [
    "blend",
    "classify",
    "ma_angles",
]
