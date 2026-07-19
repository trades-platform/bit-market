"""Screening orchestrator: groups -> codes -> OHLCV -> ranked results."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, cast

import pandas as pd
from core_data import Frequency
import numpy as np
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.instrument import InstrumentType
from app.crud.group import blacklisted_futures_codes
from app.services.futures import classify_future_category, future_domain_for_code
from app.services.instrument_scope import resolve_by_type, resolve_instruments
from app.services.kline.cache import get_screening_kline_cache
from app.services.screening.provider import SUPPORTED_FREQUENCIES, MarketDataProvider
from app.services.screening.registry import ScreenerRegistry, registry
from app.services.screening.screener import (
    MultiFrequencyScreener,
    Screener,
    is_multi_frequency,
)
from app.core.timing import log_timing
from app.services.indicators import MIN_BARS, get_engine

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


@dataclass(frozen=True)
class ScreenJobSpec:
    """One screener job within a batch: screener + frequency + params."""

    screener: str
    frequency: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BatchOutcome:
    """Outcome of one batched job: a successful run or a per-job error."""

    screener: str
    frequency: str
    run: ScreenRun | None = None
    error: str | None = None


@dataclass
class _PreparedJob:
    """A validated batch job carrying everything compute needs."""

    index: int
    screener_name: str
    screener: Any
    parsed: Any
    params: dict[str, Any]
    multi: bool
    frequencies: list[str]
    run_frequency: str
    min_bars: int


def _eval_single(
    screener: Screener,
    parsed: Any,
    freq: str,
    min_bars: int,
    data: dict[str, pd.DataFrame],
    name_by_code: dict[str, str],
) -> tuple[list[ScreenResult], list[str], int]:
    """Per-code evaluation of a single-frequency screener (no sort/normalize).

    Shared by the sequential path and the process-pool workers, so it stays a
    plain, picklable module-level function. Returns raw ``(results, skipped,
    evaluated)``; ordering and cross-sectional normalization are the caller's job.
    """
    results: list[ScreenResult] = []
    skipped: list[str] = []
    evaluated = 0
    for code, df in data.items():
        if len(df) < min_bars:
            skipped.append(code)
            continue
        has_usable_data = getattr(screener, "has_usable_data", None)
        if has_usable_data is not None and not has_usable_data(df, parsed):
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
    return results, skipped, evaluated


def _eval_multi(
    screener: MultiFrequencyScreener,
    parsed: Any,
    min_bars: int,
    frequencies: list[str],
    data_by_freq: dict[str, dict[str, pd.DataFrame]],
    screen_codes: list[str],
    name_by_code: dict[str, str],
) -> tuple[list[ScreenResult], list[str], int]:
    """Per-code evaluation of a multi-frequency screener (no sort/normalize)."""
    results: list[ScreenResult] = []
    skipped: list[str] = []
    evaluated = 0
    for code in screen_codes:
        frames: dict[str, pd.DataFrame] = {}
        ok = True
        for f in frequencies:
            df = data_by_freq[f].get(code)
            if df is None or len(df) < min_bars:
                ok = False
                break
            frames[f] = df
        if not ok:
            skipped.append(code)
            continue
        evaluated += 1
        hit = screener.evaluate_multi(frames, parsed)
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
    return results, skipped, evaluated


def _prewarm_frames(
    jobs: list[Any],
    data_by_freq: dict[str, dict[str, pd.DataFrame]],
) -> None:
    """Compute shared indicator columns once per frame so overlapping jobs reuse.

    Several screeners derive the same core-ti columns (e.g. ``ma_angle_20`` is
    needed by the angle, the angle-streak and the trend-quadrant screeners).
    Evaluating them as separate jobs would recompute those columns once per job.
    Each screener may declare a ``prewarm_indicators(params)`` hint; here we take
    the union per frequency and compute it on every frame in place. core-ti skips
    a column that is already present, so each job's own engine call then becomes a
    lookup. The enrichment is numerically identical to per-job computation.

    Frames come from a fresh fetch (the disk cache deserializes a new object per
    read), so mutating them in place is local to this batch.
    """
    wanted: dict[str, set[tuple[str, tuple[tuple[str, Any], ...]]]] = {}
    for job in jobs:
        screener = registry.get(job.screener_name)
        prewarm = getattr(screener, "prewarm_indicators", None)
        if prewarm is None:
            continue
        parsed = screener.params_model(**job.params)
        for name, kwargs in prewarm(parsed):
            item = (name, tuple(sorted(kwargs.items())))
            for f in job.frequencies:
                wanted.setdefault(f, set()).add(item)
    if not wanted:
        return
    engine = get_engine()
    for f, items in wanted.items():
        frames = data_by_freq.get(f)
        if not frames:
            continue
        for df in frames.values():
            # Mirror the screeners' own warm-up gate: a frame too short to
            # evaluate is skipped (the screener returns ``None`` for it anyway),
            # which also keeps the indicator math off barely-warmed windows.
            if len(df) < MIN_BARS:
                continue
            for name, kwitems in items:
                getattr(engine, name)(df, **dict(kwitems))


class ScreeningService:
    """Runs one screener over the instruments of a batch of groups."""

    def __init__(
        self,
        provider: MarketDataProvider | None = None,
        screener_registry: ScreenerRegistry = registry,
    ) -> None:
        if provider is None:
            settings = get_settings()
            provider = MarketDataProvider(
                cache=get_screening_kline_cache(),
                chunk_size=settings.screening_fetch_chunk_size,
                max_workers=settings.screening_fetch_max_workers,
            )
        self._provider = provider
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
        market: str | None = None,
    ) -> ScreenRun:
        screener = self._registry.get(screener_name)  # raises KeyError if unknown
        parsed = screener.params_model(**(params or {}))

        multi_frequency = is_multi_frequency(screener)
        # A multi-frequency screener declares its own frequencies and ignores the
        # request ``frequency``; only single-frequency screeners validate it.
        freq = frequency or _DEFAULT_FREQUENCY
        if multi_frequency:
            frequencies = list(cast(MultiFrequencyScreener, screener).frequencies)
            run_frequency = "+".join(frequencies)
        else:
            self._validate_frequency(screener, screener_name, freq)
            frequencies = [freq]
            run_frequency = freq

        with log_timing("screen.run", threshold_ms=1500, screener=screener_name, freq=freq):
            name_by_code, markets, screen_codes = await self._resolve_scope(
                session, user_id, group_ids, instrument_type, futures_category, codes, market
            )

            min_bars = screener.required_bars(parsed)
            # Screeners share one warm-up threshold (``MIN_BARS``); fetch at
            # least that much history. ``max`` keeps room for any future screener
            # that needs more. Codes with less history fail the skip check below.
            fetch_bars = max(min_bars, MIN_BARS)

            # Each frequency is an independent blocking fetch; run them
            # concurrently off the event loop so they overlap.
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

            if multi_frequency:
                base_skipped = sorted({code for _data, sk in fetched for code in sk})
                results, skipped, evaluated = self._compute_multi(
                    cast(MultiFrequencyScreener, screener),
                    parsed,
                    min_bars,
                    frequencies,
                    data_by_freq,
                    base_skipped,
                    screen_codes,
                    name_by_code,
                )
            else:
                results, skipped, evaluated = self._compute_single(
                    cast(Screener, screener),
                    parsed,
                    freq,
                    min_bars,
                    data_by_freq[freq],
                    list(fetched[0][1]),
                    name_by_code,
                )

        results = self._normalize(screener, results)
        return ScreenRun(
            screener=screener_name,
            frequency=run_frequency,
            results=results,
            skipped=skipped,
            evaluated=evaluated,
        )

    async def run_batch(
        self,
        session: AsyncSession,
        user_id: int,
        group_ids: list[int],
        jobs: list[ScreenJobSpec],
        instrument_type: InstrumentType | None = None,
        futures_category: str | None = None,
        codes: list[str] | None = None,
        market: str | None = None,
    ) -> list[BatchOutcome]:
        """Run many screener jobs over a single shared scope and data fetch.

        The frontend issues one ``(screener, frequency, params)`` job per column.
        Running them as independent requests repeats the scope resolution and —
        worse — re-fetches and re-deserializes the same per-frequency frames once
        per job, all contending on the GIL and the single event loop. This
        batches the work: resolve the scope once, fetch each distinct frequency
        once, then evaluate every job over the shared frames. Invalid jobs
        (unknown screener, bad params or frequency) become per-job errors instead
        of failing the whole batch. Outcomes are returned in input order.
        """
        outcomes: list[BatchOutcome | None] = [None] * len(jobs)
        prepared: list[_PreparedJob] = []
        for index, job in enumerate(jobs):
            try:
                screener = self._registry.get(job.screener)
                parsed = screener.params_model(**(job.params or {}))
                multi = is_multi_frequency(screener)
                freq = job.frequency or _DEFAULT_FREQUENCY
                if multi:
                    frequencies = list(cast(MultiFrequencyScreener, screener).frequencies)
                    run_frequency = "+".join(frequencies)
                else:
                    self._validate_frequency(screener, job.screener, freq)
                    frequencies = [freq]
                    run_frequency = freq
            except (KeyError, ValueError, TypeError) as exc:
                outcomes[index] = BatchOutcome(
                    screener=job.screener, frequency=job.frequency, error=str(exc)
                )
                continue
            prepared.append(
                _PreparedJob(
                    index=index,
                    screener_name=job.screener,
                    screener=screener,
                    parsed=parsed,
                    params=dict(job.params or {}),
                    multi=multi,
                    frequencies=frequencies,
                    run_frequency=run_frequency,
                    min_bars=screener.required_bars(parsed),
                )
            )

        if prepared:
            from app.core.parallel import auto_workers
            from app.services.screening.parallel import (
                ShardJob,
                evaluate_shard,
                run_parallel,
            )

            settings = get_settings()
            workers = auto_workers(settings.screening_max_workers)
            with log_timing(
                "screen.batch", threshold_ms=1500, jobs=len(prepared)
            ) as span:
                name_by_code, markets, screen_codes = await self._resolve_scope(
                    session, user_id, group_ids, instrument_type, futures_category, codes, market
                )

                # Fetch each distinct frequency once, at the largest bar
                # requirement across the jobs that use it. Cache hits return the
                # full stored history regardless, so the per-job ``min_bars`` skip
                # check inside compute stays correct for jobs needing fewer bars.
                freq_bars: dict[str, int] = {}
                for job in prepared:
                    need = max(job.min_bars, MIN_BARS)
                    for f in job.frequencies:
                        freq_bars[f] = max(freq_bars.get(f, 0), need)

                freqs = list(freq_bars)
                fetched = await asyncio.gather(
                    *[
                        asyncio.to_thread(
                            self._provider.fetch,
                            screen_codes,
                            min_bars=freq_bars[f],
                            freq=f,
                            markets=markets,
                        )
                        for f in freqs
                    ]
                )
                data_by_freq = {f: fetched[i][0] for i, f in enumerate(freqs)}
                skipped_by_freq = {f: fetched[i][1] for i, f in enumerate(freqs)}

                shard_jobs = [
                    ShardJob(
                        index=job.index,
                        screener_name=job.screener_name,
                        params=job.params,
                        multi=job.multi,
                        frequencies=tuple(job.frequencies),
                        min_bars=job.min_bars,
                    )
                    for job in prepared
                ]

                # The per-code compute is pure-Python and GIL-bound, so neither
                # asyncio nor threads parallelize it; a large universe fans out
                # across CPU cores via a process pool, while small batches run
                # inline to dodge the fork/pickle overhead. Either way the work
                # runs off the event loop. ``_prewarm_frames`` (inside the shard)
                # computes shared indicator columns once so overlapping jobs reuse
                # them. Results are merged and normalized over the full universe.
                units = len(screen_codes) * max(1, len(shard_jobs))
                use_parallel = (
                    workers > 1
                    and len(screen_codes) > 1
                    and units >= settings.screening_parallel_min_units
                )
                if use_parallel:
                    merged = await asyncio.to_thread(
                        run_parallel,
                        shard_jobs,
                        data_by_freq,
                        screen_codes,
                        name_by_code,
                        workers,
                    )
                else:
                    merged = await asyncio.to_thread(
                        evaluate_shard,
                        shard_jobs,
                        data_by_freq,
                        screen_codes,
                        name_by_code,
                    )
                span["codes"] = len(screen_codes)
                span["parallel"] = use_parallel
                if use_parallel:
                    span["workers"] = min(workers, len(screen_codes))

                # Rank ties by the code's position in the universe so the result
                # order is independent of how the work was sharded (a shard fan-out
                # otherwise concatenates equal-score rows in worker order).
                code_order = {code: i for i, code in enumerate(screen_codes)}
                for job in prepared:
                    raw_results, eval_skipped, evaluated = merged[job.index]
                    base = {
                        code
                        for f in job.frequencies
                        for code in skipped_by_freq.get(f, [])
                    }
                    skipped = sorted(base | set(eval_skipped))
                    ranked = sorted(
                        raw_results,
                        key=lambda r: (-r.score, code_order.get(r.code, len(code_order))),
                    )
                    results = self._normalize(job.screener, ranked)
                    outcomes[job.index] = BatchOutcome(
                        screener=job.screener_name,
                        frequency=job.run_frequency,
                        run=ScreenRun(
                            screener=job.screener_name,
                            frequency=job.run_frequency,
                            results=results,
                            skipped=skipped,
                            evaluated=evaluated,
                        ),
                    )

        return cast("list[BatchOutcome]", outcomes)

    def _validate_frequency(self, screener: Any, screener_name: str, freq: str) -> None:
        """Reject an unsupported or screener-disallowed single-frequency request."""
        if freq not in SUPPORTED_FREQUENCIES:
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

    async def _resolve_scope(
        self,
        session: AsyncSession,
        user_id: int,
        group_ids: list[int],
        instrument_type: InstrumentType | None,
        futures_category: str | None,
        codes: list[str] | None,
        market: str | None = None,
    ) -> tuple[dict[str, str], dict[str, str], list[str]]:
        """Resolve the screen scope to ``(name_by_code, markets, screen_codes)``.

        ``codes`` is an ad-hoc code list (e.g. ETF constituents) that bypasses the
        DB entirely: no instrument rows, no futures category narrowing or
        blacklist. ``instrument_type`` screens every instrument of that type
        (including ungrouped ones); otherwise the union of the given groups.
        """
        markets: dict[str, str] = {}
        if codes:
            name_by_code = {c: c for c in codes}
            # Route every ad-hoc code through the caller-supplied domain
            # (e.g. cn_industry for sector boards) so board names/codes hit
            # the right backend instead of the default chain (which skips
            # them). ``market`` is validated upstream against SCREEN_MARKETS.
            if market:
                markets = {c: market for c in codes}
            return name_by_code, markets, list(name_by_code)

        if instrument_type is not None:
            instruments = await resolve_by_type(session, user_id, instrument_type)
        else:
            instruments = await resolve_instruments(session, user_id, group_ids)

        # Futures-only: narrow to the requested category (index/continuous/main)
        # and drop blacklisted contracts. Non-futures instruments are untouched.
        if futures_category is not None:
            instruments = [
                inst
                for inst in instruments
                if inst.type != InstrumentType.FUTURES
                or classify_future_category(inst.code) == futures_category
            ]
        blacklist = await blacklisted_futures_codes(session, user_id)
        if blacklist:
            instruments = [inst for inst in instruments if inst.code not in blacklist]

        name_by_code = {inst.code: inst.name for inst in instruments}
        # Route each futures code to its nanhua market domain; equities/ETFs stay
        # on the default backend.
        markets = {
            inst.code: future_domain_for_code(inst.code)
            for inst in instruments
            if inst.type == InstrumentType.FUTURES
        }
        # HK / US equities must be routed through their own domain (the free-
        # backend chain) — tickflow doesn't serve hk_stock/us_stock, so leaving
        # them on the default source makes the whole screen come back empty.
        # See MarketDataProvider._source_for_market.
        for inst in instruments:
            if inst.type == InstrumentType.HK_STOCK:
                markets[inst.code] = "hk_stock"
            elif inst.type == InstrumentType.US_STOCK:
                markets[inst.code] = "us_stock"
        return name_by_code, markets, list(name_by_code)

    def _compute_single(
        self,
        screener: Screener,
        parsed: Any,
        freq: str,
        min_bars: int,
        data: dict[str, pd.DataFrame],
        base_skipped: list[str],
        name_by_code: dict[str, str],
    ) -> tuple[list[ScreenResult], list[str], int]:
        """Evaluate a single-frequency screener over already-fetched frames."""
        with log_timing("screen.compute", threshold_ms=200) as span:
            results, eval_skipped, evaluated = _eval_single(
                screener, parsed, freq, min_bars, data, name_by_code
            )
            results.sort(key=lambda r: r.score, reverse=True)
            skipped = sorted(set(base_skipped) | set(eval_skipped))
            span["evaluated"] = evaluated
            span["matched"] = len(results)
        return results, skipped, evaluated

    def _compute_multi(
        self,
        screener: MultiFrequencyScreener,
        parsed: Any,
        min_bars: int,
        frequencies: list[str],
        data_by_freq: dict[str, dict[str, pd.DataFrame]],
        base_skipped: list[str],
        screen_codes: list[str],
        name_by_code: dict[str, str],
    ) -> tuple[list[ScreenResult], list[str], int]:
        """Evaluate a multi-frequency screener over already-fetched frames."""
        with log_timing("screen.compute", threshold_ms=200) as span:
            results, eval_skipped, evaluated = _eval_multi(
                screener, parsed, min_bars, frequencies, data_by_freq, screen_codes, name_by_code
            )
            results.sort(key=lambda r: r.score, reverse=True)
            skipped = list(base_skipped)
            seen = set(skipped)
            for code in eval_skipped:
                if code not in seen:
                    skipped.append(code)
                    seen.add(code)
            span["evaluated"] = evaluated
            span["matched"] = len(results)
        return results, skipped, evaluated

    def _normalize(
        self, screener: Any, results: list[ScreenResult]
    ) -> list[ScreenResult]:
        """Cross-sectional z-score normalization for screeners that declare it."""
        if not (getattr(screener, "cross_sectional", False) and results):
            return results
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
        return sorted(normalized, key=lambda r: r.score, reverse=True)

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
        # Empty means every globally supported request frequency is allowed.
        "supported_frequencies": list(
            getattr(screener, "supported_frequencies", ())
        ),
        # Non-empty for multi-frequency screeners; the UI then locks the period
        # frequency selector since the screener fetches these fixed frequencies.
        "frequencies": list(getattr(screener, "frequencies", ())),
    }
