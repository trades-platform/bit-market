"""analyze_trends with an in-memory BarsSource (§6.7)."""

from __future__ import annotations

import asyncio

import numpy as np
import pytest

from app.services.strategy.momentum.errors import ConfigurationError
from app.services.trend_insight import (
    FETCH_MARGIN,
    FetchResult,
    RulesSummarizer,
    Subject,
    Summary,
    analyze_trend,
    analyze_trends,
    bars_from_kline,
    resolve_profile,
)
from tests.services.trend_insight.helpers import kline, load_bars, noisy

PROFILE = resolve_profile("default")


class FakeBarsSource:
    def __init__(self, results: dict[str, FetchResult]) -> None:
        self.results = results
        self.calls: list[tuple[list[str], int]] = []

    async def fetch_many(self, subjects, bars):
        self.calls.append(([s.code for s in subjects], bars))
        return {s.code: self.results[s.code] for s in subjects if s.code in self.results}


def ok(df):
    return FetchResult("ok", bars_from_kline(df))


@pytest.fixture
def source():
    return FakeBarsSource({
        "A": ok(load_bars()),
        "B": ok(kline(noisy(300, 0.003, seed=4))),
        "SHORT": ok(kline(np.geomspace(10, 11, 40))),
        "NONE": FetchResult("no_data"),
        "ERR": FetchResult("error", detail="boom"),
        "BAD": FetchResult("ok", bars=object()),          # compute() raises on this
    })


async def test_order_dedupe_and_statuses(source):
    subjects = [Subject(c) for c in ("B", "A", "NONE", "B", "ERR", "SHORT", "BAD", "MISSING")]
    reports = await analyze_trends(subjects, source)
    assert [r.subject.code for r in reports] == ["B", "A", "NONE", "ERR", "SHORT", "BAD", "MISSING"]
    status = {r.subject.code: r.status for r in reports}
    assert status == {"B": "ok", "A": "ok", "NONE": "no_data", "ERR": "error", "SHORT": "insufficient",
                      "BAD": "error", "MISSING": "no_data"}
    by = {r.subject.code: r for r in reports}
    assert by["ERR"].error == "boom" and by["BAD"].error
    assert by["SHORT"].brief is not None and by["SHORT"].brief.labels.direction == "unknown"
    assert by["A"].bars_used == len(load_bars()) and by["A"].frame is None
    assert all(r.summary is None for r in reports)
    assert source.calls == [(["B", "A", "NONE", "ERR", "SHORT", "BAD", "MISSING"],
                             PROFILE.required_bars + FETCH_MARGIN)]


async def test_to_jsonable_never_outputs_frame(source):
    report = (await analyze_trends([Subject("A", "甲")], source, keep_frame=True))[0]
    assert report.frame is not None
    out = report.to_jsonable("compact", 3)
    assert set(out) == {"code", "name", "status", "error", "bars_used", "brief", "summary"}
    assert out["name"] == "甲" and len(out["brief"]["recent"]["date"]) == 3


async def test_source_failure_raises_and_bad_profile_raises(source):
    class Broken:
        async def fetch_many(self, subjects, bars):
            raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        await analyze_trends([Subject("A")], Broken())
    with pytest.raises(ConfigurationError):
        await analyze_trends([Subject("A")], source, "nope")
    assert await analyze_trends([], source) == []


async def test_summarizer_concurrency_cap_and_eligibility(source):
    class Counting:
        def __init__(self):
            self.active = self.peak = 0
            self.seen: list[str] = []

        async def summarize(self, brief):
            self.active += 1
            self.peak = max(self.peak, self.active)
            await asyncio.sleep(0.01)
            self.active -= 1
            self.seen.append(brief.subject.code)
            return Summary("h", "t", "rules")

    source.results.update({f"X{i}": source.results["B"] for i in range(6)})
    codes = ["A", "B", "SHORT", "NONE", "ERR", *(f"X{i}" for i in range(6))]
    summ = Counting()
    reports = await analyze_trends([Subject(c) for c in codes], source, summarizer=summ,
                                   summarize_concurrency=2)
    assert summ.peak == 2
    assert sorted(summ.seen) == sorted(["A", "B", "SHORT", *(f"X{i}" for i in range(6))])
    by = {r.subject.code: r for r in reports}
    assert by["NONE"].summary is None and by["SHORT"].summary is not None


async def test_summarizer_exception_isolated(source):
    class Flaky:
        async def summarize(self, brief):
            if brief.subject.code == "A":
                raise RuntimeError("bad")
            return await RulesSummarizer().summarize(brief)

    a, b = await analyze_trends([Subject("A"), Subject("B")], source, summarizer=Flaky())
    assert a.status == "error" and "bad" in a.error and a.brief is not None
    assert b.status == "ok" and b.summary.source == "rules"


async def test_analyze_trend_single(source):
    report = await analyze_trend(Subject("B"), source, summarizer=RulesSummarizer())
    assert report.status == "ok" and report.summary.headline.startswith("B · ")
