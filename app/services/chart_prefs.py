"""Chart-preferences document: whitelist constants, defaults, migration.

The preferences document is stored and transferred whole (one JSON blob
per user, ``ChartPreference``); this module owns everything about its
*shape*: which intervals and grid column counts are legal, what the
application defaults are, and how older schema generations migrate
forward. Migration runs server-side on read (and on writes that carry an
older generation — the one-time adoption path), so the client carries no
schema history at all.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.services.kline.models import IndicatorConfig

#: Schema generation of the preferences document. History mirrors the
#: pre-sync localStorage generations (v2 rs.window meaning change, v3
#: window input removed, v4 benchmark checkbox list removed, v5 renderer
#: preference removed); v5 is the first server-synced generation.
SCHEMA_VERSION = 5

#: Interval values the backend serves (the chart interval chips). Kept in
#: source-sync with the frontend ``INTERVAL_VALUES`` (intervals.ts).
CHART_INTERVALS: tuple[str, ...] = (
    "1m", "5m", "15m", "30m", "60m", "2h", "1d", "1w", "1M",
)

#: Chart-wall grid column counts (0 = responsive auto-fill). Mirrors the
#: frontend ``VALID_GRID_COLS`` (chartPrefs store).
VALID_GRID_COLS: tuple[int, ...] = (0, 2, 3, 4, 6)

DEFAULT_INTERVALS: tuple[str, ...] = ("1d",)
DEFAULT_GRID_COLS = 0
DEFAULT_GRID_INTERVAL = "1d"


def default_config() -> dict[str, Any]:
    """The default indicator configuration, as a plain document dict —
    the same defaults the frontend's ``defaultIndicatorConfig`` renders
    before any stored preferences apply."""
    # Colors mirror the frontend defaults (DEFAULT_MA_COLORS / BollConfig in
    # types.ts) so a fresh user's first paint and the server-served defaults
    # are visually identical — no flash-of-different-colors on sync.
    return IndicatorConfig(
        ma=[
            {"period": 20, "color": "#FF1493", "width": 1, "enabled": True},
            {"period": 60, "color": "#228B22", "width": 1, "enabled": True},
        ],
        boll={"enabled": False, "color": "#FB8C00"},
        macd={"enabled": False},
        rs={"enabled": False},
        volume=True,
    ).model_dump()


def default_document() -> dict[str, Any]:
    return {
        "intervals": list(DEFAULT_INTERVALS),
        "config": default_config(),
        "gridCols": DEFAULT_GRID_COLS,
        "gridInterval": DEFAULT_GRID_INTERVAL,
    }


def migrate(version: int, document: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Bring a stored document up to :data:`SCHEMA_VERSION`.

    Defensive by design — a malformed field falls back to its default
    rather than failing the read (a corrupt preferences blob must never
    keep the charts from opening). Pre-v4 documents additionally have the
    legacy RS fields coerced: ``rs.window`` changed meaning in v2 and the
    UI stopped offering a window in v3, and the benchmark checkbox list
    was removed in v4, so both reset (the pre-sync client did the same).
    """
    doc = dict(document) if isinstance(document, dict) else {}
    if version < 4:
        config = dict(doc.get("config") or {})
        rs = dict(config.get("rs") or {})
        rs["window"] = 0
        rs["benchmarks"] = []
        config["rs"] = rs
        doc["config"] = config
    # v5 dropped the renderer preference; anything else unknown rides
    # along harmlessly and is dropped on the next full-document write.
    ivs = [v for v in (doc.get("intervals") or []) if v in CHART_INTERVALS]
    doc["intervals"] = ivs or list(DEFAULT_INTERVALS)
    doc["gridCols"] = (
        doc.get("gridCols")
        if doc.get("gridCols") in VALID_GRID_COLS
        else DEFAULT_GRID_COLS
    )
    doc["gridInterval"] = (
        doc.get("gridInterval")
        if doc.get("gridInterval") in CHART_INTERVALS
        else DEFAULT_GRID_INTERVAL
    )
    # Re-parse the config through the Pydantic model so missing fields
    # fill from the defaults and invalid values surface now, not later.
    doc["config"] = IndicatorConfig.model_validate(doc.get("config") or {}).model_dump()
    return SCHEMA_VERSION, doc


class ChartPrefsDocument(BaseModel):
    """The wire shape of the preferences document (validated on write)."""

    version: int = Field(ge=1)
    intervals: list[str] = Field(min_length=1)
    config: IndicatorConfig
    gridCols: int
    gridInterval: str

    @field_validator("intervals")
    @classmethod
    def _intervals_served(cls, v: list[str]) -> list[str]:
        unknown = [iv for iv in v if iv not in CHART_INTERVALS]
        if unknown:
            raise ValueError(f"unsupported intervals: {unknown}")
        return v

    @field_validator("gridInterval")
    @classmethod
    def _grid_interval_served(cls, v: str) -> str:
        if v not in CHART_INTERVALS:
            raise ValueError(f"unsupported interval: {v!r}")
        return v

    @field_validator("gridCols")
    @classmethod
    def _grid_cols_valid(cls, v: int) -> int:
        if v not in VALID_GRID_COLS:
            raise ValueError(f"unsupported grid column count: {v!r}")
        return v
