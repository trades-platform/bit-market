"""Analysis orchestrator: scope -> dual-frequency OHLCV -> quadrant scores."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from core_data import Frequency
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timing import log_timing
from app.models.instrument import InstrumentType
from app.services.analysis.scoring import MIN_BARS, blend, classify, ma_angles
from app.services.instrument_scope import resolve_by_type, resolve_instruments
from app.services.screening.provider import MarketDataProvider

#: Intraday + daily frequencies blended into every score.
_INTRADAY_FREQUENCY = Frequency.HOUR_2.value
_DAILY_FREQUENCY = Frequency.DAILY.value


@dataclass(frozen=True)
class AnalysisResult:
    code: str
    name: str
    short_score: float
    long_score: float
    group: int
    snapshot: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AnalysisRun:
    results: list[AnalysisResult]
    skipped: list[str]


class AnalysisService:
    """Scores a batch of instruments on short/long trend strength."""

    def __init__(self, provider: MarketDataProvider | None = None) -> None:
        self._provider = provider or MarketDataProvider()

    async def run(
        self,
        session: AsyncSession,
        user_id: int,
        group_ids: list[int],
        instrument_type: InstrumentType | None = None,
    ) -> AnalysisRun:
        with log_timing("analysis.run", threshold_ms=1500):
            # ``instrument_type`` analyses every instrument of that type
            # (including ungrouped ones); otherwise the union of the groups.
            if instrument_type is not None:
                instruments = await resolve_by_type(session, user_id, instrument_type)
            else:
                instruments = await resolve_instruments(session, user_id, group_ids)
            name_by_code = {inst.code: inst.name for inst in instruments}
            codes = list(name_by_code)

            # Both frequencies are blocking network IO; fetch them concurrently
            # off the event loop so requests can overlap. ``MIN_BARS`` is also the
            # warm-up/skip threshold applied per frequency inside ``ma_angles``.
            (intraday_data, _), (daily_data, _) = await asyncio.gather(
                asyncio.to_thread(
                    self._provider.fetch, codes, min_bars=MIN_BARS, freq=_INTRADAY_FREQUENCY
                ),
                asyncio.to_thread(
                    self._provider.fetch, codes, min_bars=MIN_BARS, freq=_DAILY_FREQUENCY
                ),
            )

            results: list[AnalysisResult] = []
            skipped: list[str] = []
            with log_timing("analysis.compute", threshold_ms=200) as span:
                for code in codes:
                    intraday_df = intraday_data.get(code)
                    daily_df = daily_data.get(code)
                    intraday = ma_angles(intraday_df) if intraday_df is not None else None
                    daily = ma_angles(daily_df) if daily_df is not None else None
                    if intraday is None or daily is None:
                        skipped.append(code)
                        continue

                    short_score = blend(intraday[0], daily[0])
                    long_score = blend(intraday[1], daily[1])
                    results.append(
                        AnalysisResult(
                            code=code,
                            name=name_by_code.get(code, code),
                            short_score=round(short_score, 4),
                            long_score=round(long_score, 4),
                            group=classify(short_score, long_score),
                            snapshot={
                                "intraday": {
                                    "ma20": round(intraday[0], 4),
                                    "ma60": round(intraday[1], 4),
                                },
                                "daily": {
                                    "ma20": round(daily[0], 4),
                                    "ma60": round(daily[1], 4),
                                },
                            },
                        )
                    )

                # Group ascending, then strongest first within each quadrant.
                results.sort(key=lambda r: (r.group, -r.long_score, -r.short_score))
                span["analysed"] = len(results)
                span["skipped"] = len(skipped)

        return AnalysisRun(results=results, skipped=skipped)
