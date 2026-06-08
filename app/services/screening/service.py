"""Screening orchestrator: groups -> codes -> OHLCV -> ranked results."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from core_data import Frequency
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud import group as group_crud
from app.crud import instrument as instrument_crud
from app.models.instrument import Instrument, InstrumentType
from app.services.screening.provider import SUPPORTED_FREQUENCIES, MarketDataProvider
from app.services.screening.registry import ScreenerRegistry, registry
from app.core.timing import log_timing

# Instrument types eligible for screening (futures excluded).
_SUPPORTED_TYPES = {
    InstrumentType.ETF,
    InstrumentType.CN_STOCK,
    InstrumentType.HK_STOCK,
    InstrumentType.US_STOCK,
}

_DEFAULT_FREQUENCY = Frequency.DAILY.value


@dataclass(frozen=True)
class ScreenResult:
    code: str
    name: str
    score: float
    snapshot: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ScreenRun:
    screener: str
    frequency: str
    results: list[ScreenResult]
    skipped: list[str]
    evaluated: int


class ScreeningService:
    """Runs one screener over the instruments of a batch of groups."""

    def __init__(
        self,
        provider: MarketDataProvider | None = None,
        screener_registry: ScreenerRegistry = registry,
    ) -> None:
        self._provider = provider or MarketDataProvider()
        self._registry = screener_registry

    async def _resolve_instruments(
        self, session: AsyncSession, user_id: int, group_ids: list[int]
    ) -> list[Instrument]:
        """Union of supported instruments across the user's selected groups.

        De-duplicated by code; groups not owned by the user contribute nothing.
        """
        by_code: dict[str, Instrument] = {}
        with log_timing("db.resolve_instruments", threshold_ms=50, groups=len(group_ids)) as span:
            for group_id in group_ids:
                group = await group_crud.get_group(session, user_id, group_id)
                if group is None:
                    continue
                for inst in await group_crud.list_group_instruments(session, group):
                    if inst.type not in _SUPPORTED_TYPES:
                        continue
                    by_code.setdefault(inst.code, inst)
            span["resolved"] = len(by_code)
        return list(by_code.values())

    async def _resolve_by_type(
        self, session: AsyncSession, user_id: int, inst_type: InstrumentType
    ) -> list[Instrument]:
        """All of the user's instruments of ``inst_type`` (grouped or not)."""
        with log_timing("db.resolve_by_type", threshold_ms=50, type=inst_type.value) as span:
            instruments = await instrument_crud.list_instruments(session, user_id, inst_type)
            span["resolved"] = len(instruments)
        return instruments

    async def run(
        self,
        session: AsyncSession,
        user_id: int,
        group_ids: list[int],
        screener_name: str,
        params: dict[str, Any] | None = None,
        frequency: str | None = None,
        instrument_type: InstrumentType | None = None,
    ) -> ScreenRun:
        screener = self._registry.get(screener_name)  # raises KeyError if unknown
        parsed = screener.params_model(**(params or {}))

        freq = frequency or _DEFAULT_FREQUENCY
        if freq not in SUPPORTED_FREQUENCIES:
            raise ValueError(
                f"Unsupported frequency '{freq}'. "
                f"Supported: {list(SUPPORTED_FREQUENCIES)}"
            )

        with log_timing("screen.run", threshold_ms=1500, screener=screener_name, freq=freq):
            # ``instrument_type`` screens every instrument of that type (including
            # ungrouped ones); otherwise screen the union of the given groups.
            if instrument_type is not None:
                instruments = await self._resolve_by_type(session, user_id, instrument_type)
            else:
                instruments = await self._resolve_instruments(session, user_id, group_ids)
            name_by_code = {inst.code: inst.name for inst in instruments}
            codes = list(name_by_code)

            min_bars = screener.required_bars(parsed)
            # ``fetch`` is blocking (network IO); run it off the event loop so
            # concurrent screen requests can overlap their data fetches.
            data, skipped = await asyncio.to_thread(
                self._provider.fetch, codes, min_bars=min_bars, freq=freq
            )

            results: list[ScreenResult] = []
            evaluated = 0
            with log_timing("screen.compute", threshold_ms=200) as span:
                for code, df in data.items():
                    if len(df) < min_bars:
                        skipped.append(code)
                        continue
                    evaluated += 1
                    hit = screener.evaluate(df, parsed, freq)
                    if hit is None:
                        continue
                    results.append(
                        ScreenResult(
                            code=code,
                            name=name_by_code.get(code, code),
                            score=hit.score,
                            snapshot=hit.snapshot,
                        )
                    )

                results.sort(key=lambda r: r.score, reverse=True)
                span["evaluated"] = evaluated
                span["matched"] = len(results)

        return ScreenRun(
            screener=screener_name,
            frequency=freq,
            results=results,
            skipped=skipped,
            evaluated=evaluated,
        )

    def describe_screeners(self) -> list[dict[str, Any]]:
        """UI metadata for every registered screener (name, label, params)."""
        return [
            _describe_screener(self._registry.get(name))
            for name in self._registry.list_names()
        ]


def _describe_screener(screener: Any) -> dict[str, Any]:
    """Build a UI descriptor for a screener from its params model + UI hints."""
    ui: dict[str, dict[str, Any]] = getattr(screener, "param_ui", {})
    schema = screener.params_model.model_json_schema()
    props: dict[str, Any] = schema.get("properties", {})

    params: list[dict[str, Any]] = []
    for fname, prop in props.items():
        hint = ui.get(fname, {})
        spec: dict[str, Any] = {
            "name": fname,
            "label": hint.get("label") or prop.get("title") or fname,
            "default": prop.get("default"),
        }
        if hint.get("help"):
            spec["help"] = hint["help"]

        if "enum" in prop:
            spec["type"] = "enum"
            spec["options"] = hint.get("options") or [
                {"value": value, "label": str(value)} for value in prop["enum"]
            ]
        else:
            json_type = prop.get("type")
            bounds = prop
            # Optional fields (e.g. ``float | None``) are encoded as ``anyOf``
            # with a null member; use the non-null member for type and bounds.
            if json_type is None and "anyOf" in prop:
                for member in prop["anyOf"]:
                    member_type = member.get("type")
                    if member_type and member_type != "null":
                        json_type = member_type
                        bounds = member
                        break
            spec["type"] = {"integer": "int", "number": "float"}.get(json_type, "string")
            if "minimum" in bounds:
                spec["min"] = bounds["minimum"]
            if "maximum" in bounds:
                spec["max"] = bounds["maximum"]
        params.append(spec)

    return {
        "name": screener.name,
        "label": getattr(screener, "label", screener.name),
        "description": getattr(screener, "description", ""),
        "params": params,
    }
