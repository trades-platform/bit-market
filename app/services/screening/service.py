"""Screening orchestrator: groups -> codes -> OHLCV -> ranked results."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, cast

import pandas as pd
from core_data import Frequency
import numpy as np
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.instrument import InstrumentType
from app.crud.group import list_group_instruments, list_groups
from app.services.futures import classify_future_category, future_domain_for_code
from app.services.instrument_scope import resolve_by_type, resolve_instruments
from app.services.kline.cache import get_kline_cache
from app.services.screening.provider import SUPPORTED_FREQUENCIES, MarketDataProvider
from app.services.screening.registry import ScreenerRegistry, registry
from app.services.screening.screener import (
    MultiFrequencyScreener,
    Screener,
    is_multi_frequency,
)
from app.core.timing import log_timing
from app.services.indicators import MIN_BARS

_DEFAULT_FREQUENCY = Frequency.DAILY.value
#: Conventional name of the per-user futures group whose members are excluded.
_BLACKLIST_GROUP_NAME = "黑名单"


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
        self._provider = provider or MarketDataProvider(cache=get_kline_cache())
        self._registry = screener_registry

    async def run(
        self,
        session: AsyncSession,
        user_id: int,
        group_ids: list[int],
        screener_name: str,
        params: dict[str, Any] | None = None,
        frequency: str | None = None,
        instrument_type: InstrumentType | None = None,
        futures_category: str | None = None,
        codes: list[str] | None = None,
    ) -> ScreenRun:
        screener = self._registry.get(screener_name)  # raises KeyError if unknown
        parsed = screener.params_model(**(params or {}))

        multi_frequency = is_multi_frequency(screener)
        # A multi-frequency screener declares its own frequencies and ignores the
        # request ``frequency``; only single-frequency screeners validate it.
        freq = frequency or _DEFAULT_FREQUENCY
        if not multi_frequency and freq not in SUPPORTED_FREQUENCIES:
            raise ValueError(
                f"Unsupported frequency '{freq}'. "
                f"Supported: {list(SUPPORTED_FREQUENCIES)}"
            )

        # Screeners may restrict which frequencies they support (e.g. momentum
        # only supports daily).
        supported = getattr(screener, "supported_frequencies", None)
        if supported and freq not in supported:
            raise ValueError(
                f"Screener '{screener_name}' only supports frequencies "
                f"{supported}, got '{freq}'."
            )

        with log_timing("screen.run", threshold_ms=1500, screener=screener_name, freq=freq):
            # Scope resolution. ``codes`` is an ad-hoc code list (e.g. ETF
            # constituents) that bypasses the DB entirely: no instrument rows,
            # no futures category narrowing or blacklist. ``instrument_type``
            # screens every instrument of that type (including ungrouped ones);
            # otherwise the union of the given groups.
            markets: dict[str, str] = {}
            if codes:
                name_by_code = {c: c for c in codes}
            else:
                if instrument_type is not None:
                    instruments = await resolve_by_type(session, user_id, instrument_type)
                else:
                    instruments = await resolve_instruments(session, user_id, group_ids)

                # Futures-only: narrow to the requested category
                # (index/continuous/main) and drop blacklisted contracts.
                # Non-futures instruments are untouched.
                if futures_category is not None:
                    instruments = [
                        inst
                        for inst in instruments
                        if inst.type != InstrumentType.FUTURES
                        or classify_future_category(inst.code) == futures_category
                    ]
                blacklist = await self._blacklisted_futures_codes(session, user_id)
                if blacklist:
                    instruments = [inst for inst in instruments if inst.code not in blacklist]

                name_by_code = {inst.code: inst.name for inst in instruments}
                # Route each futures code to its nanhua market domain;
                # equities/ETFs stay on the default backend.
                markets = {
                    inst.code: future_domain_for_code(inst.code)
                    for inst in instruments
                    if inst.type == InstrumentType.FUTURES
                }

            screen_codes = list(name_by_code)

            min_bars = screener.required_bars(parsed)
            # Screeners share one warm-up threshold (``MIN_BARS``); fetch at
            # least that much history. ``max`` keeps room for any future screener
            # that needs more. Codes with less history fail the skip check below.
            fetch_bars = max(min_bars, MIN_BARS)

            results: list[ScreenResult] = []
            evaluated = 0
            if multi_frequency:
                mf = cast(MultiFrequencyScreener, screener)
                frequencies = mf.frequencies
                run_frequency = "+".join(frequencies)
                # Each declared frequency is an independent blocking fetch; run
                # them concurrently off the event loop so they overlap.
                fetched = await asyncio.gather(
                    *[
                        asyncio.to_thread(
                            self._provider.fetch,
                            screen_codes,
                            min_bars=fetch_bars,
                            freq=f,
                            markets=markets,
                        )
                        for f in frequencies
                    ]
                )
                data_by_freq = {f: fetched[i][0] for i, f in enumerate(frequencies)}
                skipped = sorted({code for _data, sk in fetched for code in sk})
                with log_timing("screen.compute", threshold_ms=200) as span:
                    for code in screen_codes:
                        # Evaluable only if every declared frequency has a
                        # sufficiently warmed-up series; otherwise skip.
                        frames: dict[str, pd.DataFrame] = {}
                        ok = True
                        for f in frequencies:
                            df = data_by_freq[f].get(code)
                            if df is None or len(df) < min_bars:
                                ok = False
                                break
                            frames[f] = df
                        if not ok:
                            if code not in skipped:
                                skipped.append(code)
                            continue
                        evaluated += 1
                        hit = mf.evaluate_multi(frames, parsed)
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
            else:
                sf = cast(Screener, screener)
                run_frequency = freq
                # ``fetch`` is blocking (network IO); run it off the event loop so
                # concurrent screen requests can overlap their data fetches.
                data, skipped = await asyncio.to_thread(
                    self._provider.fetch, screen_codes, min_bars=fetch_bars, freq=freq, markets=markets
                )
                with log_timing("screen.compute", threshold_ms=200) as span:
                    for code, df in data.items():
                        if len(df) < min_bars:
                            skipped.append(code)
                            continue
                        evaluated += 1
                        hit = sf.evaluate(df, parsed, freq)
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
                    skipped = sorted(set(skipped))
                    span["evaluated"] = evaluated
                    span["matched"] = len(results)

        # Cross-sectional z-score normalization for screeners that declare it.
        if getattr(screener, "cross_sectional", False) and results:
            scores = np.array([r.score for r in results], dtype=np.float64)
            mean = scores.mean()
            std = scores.std(ddof=0)
            normalized: list[ScreenResult] = []
            for r in results:
                snap = dict(r.snapshot)
                snap["raw_score"] = round(r.score, 4)
                z = 0.0 if std == 0 else (r.score - mean) / std
                normalized.append(
                    ScreenResult(
                        code=r.code,
                        name=r.name,
                        score=round(float(z), 4),
                        snapshot=snap,
                    )
                )
            results = sorted(normalized, key=lambda r: r.score, reverse=True)

        return ScreenRun(
            screener=screener_name,
            frequency=run_frequency,
            results=results,
            skipped=skipped,
            evaluated=evaluated,
        )

    async def _blacklisted_futures_codes(
        self, session: AsyncSession, user_id: int
    ) -> set[str]:
        """Codes in the user's conventional ``黑名单`` futures group (futures-only).

        Returns an empty set when no such group exists or it is empty, making
        blacklist exclusion a no-op for users who never created one.
        """
        groups = await list_groups(session, user_id, InstrumentType.FUTURES)
        group = next((g for g in groups if g.name == _BLACKLIST_GROUP_NAME), None)
        if group is None:
            return set()
        members = await list_group_instruments(session, group)
        return {inst.code for inst in members}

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
        # Non-empty for multi-frequency screeners; the UI then locks the period
        # frequency selector since the screener fetches these fixed frequencies.
        "frequencies": list(getattr(screener, "frequencies", ())),
    }
