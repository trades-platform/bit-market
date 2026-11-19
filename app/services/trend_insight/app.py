"""Application entry: fetch once, then brief (and optionally summarise) every subject."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from app.services.trend_insight.brief import Detail, TrendBrief, make_brief
from app.services.trend_insight.frame import TrendFrame, compute
from app.services.trend_insight.labels import label
from app.services.trend_insight.ports import BarsSource, FetchResult, Subject
from app.services.trend_insight.profile import TrendProfile, resolve_profile
from app.services.trend_insight.summarize import Summarizer, Summary

ReportStatus = Literal["ok", "insufficient", "no_data", "error"]

#: Extra bars requested beyond ``profile.required_bars`` (suspensions, a still-forming bar).
FETCH_MARGIN = 40


@dataclass(frozen=True)
class TrendReport:
    subject: Subject
    status: ReportStatus
    brief: TrendBrief | None = None
    summary: Summary | None = None
    bars_used: int = 0
    error: str | None = None
    frame: TrendFrame | None = None

    def to_jsonable(self, detail: Detail = "full", recent: int | None = None) -> dict:
        return {
            "code": self.subject.code,
            "name": self.subject.name,
            "status": self.status,
            "error": self.error,
            "bars_used": self.bars_used,
            "brief": None if self.brief is None else self.brief.to_jsonable(detail, recent),
            "summary": None if self.summary is None else self.summary.to_jsonable(),
        }


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _report(subject: Subject, fetched: FetchResult | None, profile: TrendProfile, keep_frame: bool) -> TrendReport:
    if fetched is None or fetched.status == "no_data":
        return TrendReport(subject, "no_data", error=None if fetched is None else fetched.detail)
    if fetched.status != "ok" or fetched.bars is None:
        return TrendReport(subject, "error", error=fetched.detail or "fetch failed")
    used = 0
    try:
        used = len(fetched.bars.close)
        if used == 0:
            return TrendReport(subject, "no_data")
        frame = compute(fetched.bars, profile)
        labels = label(frame)
        brief = make_brief(frame, labels, subject=subject)
    except Exception as exc:  # noqa: BLE001 - one subject never fails the batch
        return TrendReport(subject, "error", bars_used=used, error=_describe(exc))
    status: ReportStatus = "insufficient" if labels.direction == "unknown" else "ok"
    return TrendReport(subject, status, brief=brief, bars_used=used, frame=frame if keep_frame else None)


async def analyze_trends(
    subjects: Sequence[Subject],
    source: BarsSource,
    profile: str | TrendProfile | None = None,
    *,
    summarizer: Summarizer | None = None,
    summarize_concurrency: int = 2,
    keep_frame: bool = False,
) -> list[TrendReport]:
    """One report per distinct code, in input order (first occurrence wins).

    ``ok`` means the latest row has a direction; ``insufficient`` means bars exist but the
    direction cannot be read yet (the brief is still given). A failing ``source.fetch_many``
    raises; every per-subject failure becomes that subject's ``error`` report.
    """
    prof = resolve_profile(profile)
    unique: dict[str, Subject] = {}
    for s in subjects:
        unique.setdefault(s.code, s)
    wanted = list(unique.values())
    if not wanted:
        return []
    fetched = await source.fetch_many(wanted, prof.required_bars + FETCH_MARGIN)
    reports = [_report(s, fetched.get(s.code), prof, keep_frame) for s in wanted]
    if summarizer is None:
        return reports

    gate = asyncio.Semaphore(max(1, summarize_concurrency))

    async def run(report: TrendReport) -> TrendReport:
        if report.brief is None or report.status not in ("ok", "insufficient"):
            return report
        async with gate:
            try:
                return replace(report, summary=await summarizer.summarize(report.brief))
            except Exception as exc:  # noqa: BLE001
                return replace(report, status="error", error=_describe(exc))

    return list(await asyncio.gather(*(run(r) for r in reports)))


async def analyze_trend(
    subject: Subject,
    source: BarsSource,
    profile: str | TrendProfile | None = None,
    *,
    summarizer: Summarizer | None = None,
) -> TrendReport:
    return (await analyze_trends([subject], source, profile, summarizer=summarizer))[0]
