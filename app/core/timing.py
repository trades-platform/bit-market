"""Structured timing instrumentation for key code paths.

A single primitive, :func:`log_timing`, wraps a block of code, measures its
wall-clock duration, and emits exactly one ``event="timing"`` log line. Severity
is gated per call site by ``threshold_ms`` so only slow spans surface at
``info`` while fast ones stay at ``debug``. Aggregation (percentiles, min/max)
is intentionally left to downstream log/metrics tooling.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import structlog

logger = structlog.get_logger("timing")

#: Default threshold (ms) for call sites that do not pass one explicitly.
DEFAULT_THRESHOLD_MS = 500

_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
}


@contextmanager
def log_timing(
    op: str, threshold_ms: int = DEFAULT_THRESHOLD_MS, **fields: Any
) -> Iterator[dict[str, Any]]:
    """Time the wrapped block and emit one structured ``timing`` log line.

    On success the line is logged at ``info`` when ``duration_ms`` is at least
    ``threshold_ms`` and at ``debug`` otherwise. If the block raises, the line
    is logged at ``warning`` with ``outcome="error"`` and the exception is
    re-raised unchanged.

    Extra keyword arguments are attached as structured dimension fields (for
    example ``codes=42, freq="1d"``) and never interpolated into a message. The
    context manager yields a mutable ``dict`` so a block may attach dimensions
    only known at runtime (for example ``span["matched"] = len(results)``); those
    are merged into the emitted line.
    """
    start = time.perf_counter()
    span: dict[str, Any] = dict(fields)
    outcome = "ok"
    try:
        yield span
    except BaseException:
        outcome = "error"
        raise
    finally:
        duration_ms = round((time.perf_counter() - start) * 1000)
        if outcome == "error":
            level = "warning"
        elif duration_ms >= threshold_ms:
            level = "info"
        else:
            level = "debug"
        logger.log(
            _LEVELS[level],
            "timing",
            op=op,
            duration_ms=duration_ms,
            outcome=outcome,
            **span,
        )

