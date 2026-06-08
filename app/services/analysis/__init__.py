"""Instrument trend-analysis service.

Public surface:
- :class:`AnalysisService` — scope -> dual-frequency OHLCV -> quadrant scores.
- :class:`AnalysisResult`, :class:`AnalysisRun` — result containers.
- scoring helpers (:func:`ma_angles`, :func:`blend`, :func:`classify`).
"""

from app.services.analysis.scoring import blend, classify, ma_angles
from app.services.analysis.service import (
    AnalysisResult,
    AnalysisRun,
    AnalysisService,
)

__all__ = [
    "AnalysisResult",
    "AnalysisRun",
    "AnalysisService",
    "blend",
    "classify",
    "ma_angles",
]
