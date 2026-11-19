"""Chat entry: get_trend_brief + CacheBarsSource, and MarketDataCache.min_bars (§6.10)."""

from __future__ import annotations

import json

import pandas as pd
import pytest

from app.services.ai_insight.cache import FETCH_BARS, MarketDataCache
from app.services.ai_insight.tools import REGISTRY, ToolContext, ToolError, _get_trend_brief
from app.services.ai_insight.tools.trend import MAX_OUTPUT_CHARS
from app.services.trend_insight import FETCH_MARGIN, resolve_profile
from tests.services.trend_insight.helpers import load_bars

REQUIRED = resolve_profile("default").required_bars + FETCH_MARGIN


class FakeCache:
    def __init__(self, frames):
        self.frames = frames
        self.calls = []

    async def get(self, codes, freq, min_bars=FETCH_BARS):
        self.calls.append((list(codes), freq, min_bars))
        return {c: self.frames.get(c) for c in codes}


def _ctx(codes, owned=None, missing=()):
    bars = load_bars()
    frames = {c: (None if c in missing else bars) for c in codes}
    return ToolContext(owned=owned if owned is not None else {c: f"名{c}" for c in codes}, cache=FakeCache(frames))


async def test_defaults_to_owned_and_full_detail():
    ctx = _ctx(["510300"])
    out = await _get_trend_brief(ctx)
    assert ctx.cache.calls == [(["510300"], "1d", REQUIRED)]
    assert (out["profile"], out["detail"], out["recent"], out["truncated"]) == ("d1_default", "full", 5, False)
    res = out["results"]["510300"]
    assert res["name"] == "名510300" and res["status"] == "ok"
    assert len(res["brief"]["recent"]["date"]) == 5
    assert "summary" in res and res["summary"] is None


@pytest.mark.parametrize("k,detail", [(2, "full"), (3, "compact"), (5, "compact"), (6, "labels"), (10, "labels")])
async def test_detail_follows_code_count(k, detail):
    codes = [f"C{i}" for i in range(k)]
    out = await _get_trend_brief(_ctx(codes), codes=codes, recent=15)
    assert out["detail"] == detail
    assert out["truncated"] is (detail != "full")
    assert len(json.dumps(out, ensure_ascii=False)) <= MAX_OUTPUT_CHARS


async def test_explicit_unowned_code_and_no_data():
    ctx = _ctx(["X", "Y"], owned={}, missing=("Y",))
    out = await _get_trend_brief(ctx, codes=["X", "Y"])
    assert out["results"]["X"]["status"] == "ok" and out["results"]["X"]["name"] == ""
    assert out["results"]["Y"]["status"] == "no_data"


async def test_owned_scope_capped_at_ten():
    codes = [f"C{i}" for i in range(13)]
    out = await _get_trend_brief(_ctx(codes))
    assert len(out["results"]) == 10 and out["omitted_codes"] == 3 and out["truncated"] is True


@pytest.mark.parametrize("kwargs", [
    {"codes": [f"C{i}" for i in range(11)]},
    {"recent": 0}, {"recent": 16}, {"recent": "5"}, {"recent": True},
    {"profile": "weekly"}, {"profile": 3},
])
async def test_bad_arguments_raise_tool_error(kwargs):
    with pytest.raises(ToolError):
        await _get_trend_brief(_ctx(["A"]), **kwargs)


async def test_no_scope_raises():
    with pytest.raises(ToolError):
        await _get_trend_brief(_ctx([], owned={}))


def test_registered_schema():
    spec = REGISTRY["get_trend_brief"]
    props = spec.parameters["properties"]
    assert set(props) == {"codes", "profile", "recent"}
    assert props["codes"]["maxItems"] == 10 and props["recent"]["maximum"] == 15
    assert set(props["profile"]["enum"]) == {"default", "d1_default"}
    assert spec.parameters["additionalProperties"] is False


# ------------------------------------------------------------------ MarketDataCache.min_bars


class DepthProvider:
    """Answers ``bars`` requests with a frame whose length grows with the request (as a calendar
    lookback would), or with whatever ``answers`` scripts for that depth."""

    def __init__(self, answers=None):
        self.calls, self.answers, self.full = [], answers or {}, load_bars().assign(volume=1e6)

    def fetch(self, codes, bars, freq):
        self.calls.append((tuple(codes), bars, freq))
        if bars in self.answers:
            return {c: self.answers[bars] for c in codes if self.answers[bars] is not None}, []
        return {c: self.full.iloc[-(bars + 20):] for c in codes}, []


async def _analyze(cache):
    from app.services.ai_insight.tools.market import _analyze_range

    return await _analyze_range(ToolContext(owned={"A": "a"}, cache=cache), codes=["A"])


async def test_old_tools_see_the_same_window_in_either_call_order():
    fresh = await _analyze(MarketDataCache(provider=DepthProvider()))
    assert fresh["A"]["count"] == FETCH_BARS + 20

    old_first = MarketDataCache(provider=DepthProvider())
    assert await _analyze(old_first) == fresh
    await _get_trend_brief(ToolContext(owned={"A": "a"}, cache=old_first))
    assert await _analyze(old_first) == fresh

    trend_first = MarketDataCache(provider=DepthProvider())
    out = await _get_trend_brief(ToolContext(owned={"A": "a"}, cache=trend_first))
    assert out["results"]["A"]["status"] == "ok"
    assert await _analyze(trend_first) == fresh
    assert [c[1] for c in trend_first._provider.calls] == [REQUIRED, FETCH_BARS]


async def test_deep_read_reuses_a_long_enough_window_and_never_refetches_attempted_depth():
    prov = DepthProvider()
    cache = MarketDataCache(provider=prov)
    window = (await cache.get(["A"], "1d"))["A"]
    assert (await cache.get(["A"], "1d", min_bars=FETCH_BARS + 10))["A"] is window   # already covers it
    deep = (await cache.get(["A"], "1d", min_bars=REQUIRED))["A"]
    assert len(deep) == REQUIRED + 20
    await cache.get(["A"], "1d", min_bars=REQUIRED - 1)
    assert [c[1] for c in prov.calls] == [FETCH_BARS, REQUIRED]
    assert (await cache.get(["A"], "1d"))["A"] is window


@pytest.mark.parametrize("answer", [None, "empty", "short"])
async def test_empty_or_shallower_deep_response_keeps_existing_data(answer):
    full = load_bars()
    scripted = {None: None, "empty": full.iloc[:0], "short": full.iloc[-50:]}[answer]
    prov = DepthProvider({REQUIRED + 100: scripted})
    cache = MarketDataCache(provider=prov)
    first = (await cache.get(["A"], "1d", min_bars=REQUIRED))["A"]
    assert (await cache.get(["A"], "1d", min_bars=REQUIRED + 100))["A"] is first
    assert (await cache.get(["A"], "1d", min_bars=REQUIRED + 100))["A"] is first     # attempted: no refetch
    assert [c[1] for c in prov.calls] == [REQUIRED, REQUIRED + 100]


async def test_deep_miss_falls_back_to_the_window_entry():
    prov = DepthProvider({REQUIRED: None})
    cache = MarketDataCache(provider=prov)
    window = (await cache.get(["A"], "1d"))["A"]
    assert (await cache.get(["A"], "1d", min_bars=REQUIRED))["A"] is window


async def test_concurrent_requests_reuse_the_in_flight_fetch():
    import asyncio
    import threading

    gate = threading.Event()

    class Slow(DepthProvider):
        def fetch(self, codes, bars, freq):
            gate.wait(5)
            return super().fetch(codes, bars, freq)

    prov = Slow()
    cache = MarketDataCache(provider=prov)
    deep = asyncio.create_task(cache.get(["A"], "1d", min_bars=REQUIRED + 20))
    await asyncio.sleep(0.05)
    shallow = asyncio.create_task(cache.get(["A"], "1d", min_bars=REQUIRED))
    await asyncio.sleep(0.05)
    gate.set()
    a, b = await asyncio.gather(deep, shallow)
    assert a["A"] is b["A"] and len(a["A"]) == REQUIRED + 40
    assert [c[1] for c in prov.calls] == [REQUIRED + 20]
    assert (await cache.get(["A"], "1d", min_bars=REQUIRED + 20))["A"] is a["A"]


class GatedProvider(DepthProvider):
    """Blocks a fetch that includes a gated code until its gate opens; can fail once instead."""

    def __init__(self, gated=("A",), fail_once=False):
        import threading

        super().__init__()
        self.gate, self.gated, self.fail_once = threading.Event(), set(gated), fail_once
        self.entered = threading.Event()

    def fetch(self, codes, bars, freq):
        if self.gated & set(codes):
            self.entered.set()
            assert self.gate.wait(5)
            if self.fail_once:
                self.fail_once = False
                self.calls.append((tuple(codes), bars, freq))
                raise RuntimeError("backend down")
        return super().fetch(codes, bars, freq)


async def _entered(prov):
    import asyncio

    for _ in range(500):
        if prov.entered.is_set():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("provider never entered")


@pytest.mark.parametrize("min_bars", [FETCH_BARS, REQUIRED])
@pytest.mark.parametrize("how", ["timeout", "cancel"])
async def test_retry_after_timeout_or_cancel_reuses_the_in_flight_fetch(min_bars, how):
    import asyncio

    prov = GatedProvider()
    cache = MarketDataCache(provider=prov)
    first = asyncio.create_task(cache.get(["A"], "1d", min_bars=min_bars))
    await _entered(prov)
    if how == "cancel":
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    else:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(first, 0.05)            # cancels the waiter, never the shared fetch
        assert first.cancelled()
    retry = asyncio.create_task(cache.get(["A"], "1d", min_bars=min_bars))
    await asyncio.sleep(0.05)
    assert not retry.done()
    prov.gate.set()
    got = (await retry)["A"]
    assert got is not None and [c[1] for c in prov.calls] == [min_bars]
    assert cache._inflight == {}


async def test_different_keys_are_not_blocked_by_a_slow_fetch():
    import asyncio

    prov = GatedProvider(gated=("A",))
    cache = MarketDataCache(provider=prov)
    slow = asyncio.create_task(cache.get(["A"], "1d", min_bars=REQUIRED))
    await _entered(prov)
    other = await asyncio.wait_for(cache.get(["B"], "1d"), 2)              # completes while A is held
    deep_other = await asyncio.wait_for(cache.get(["B"], "1d", min_bars=REQUIRED), 2)
    assert other["B"] is not None and deep_other["B"] is not None and not slow.done()
    prov.gate.set()
    assert (await slow)["A"] is not None


async def test_background_failure_can_be_requested_again_and_leaks_nothing():
    import asyncio
    import gc

    loop = asyncio.get_running_loop()
    reported = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda lp, ctx: reported.append(ctx))
    try:
        prov = GatedProvider(fail_once=True)
        cache = MarketDataCache(provider=prov)
        first = asyncio.create_task(cache.get(["A"], "1d", min_bars=REQUIRED))
        await _entered(prov)
        first.cancel()                                   # nobody is left to await the failure
        with pytest.raises(asyncio.CancelledError):
            await first
        prov.gate.set()
        for _ in range(200):
            if not cache._inflight:
                break
            await asyncio.sleep(0.01)
        assert cache._inflight == {} and cache._deep == {}       # nothing committed, nothing registered
        got = (await cache.get(["A"], "1d", min_bars=REQUIRED))["A"]
        assert got is not None and [c[1] for c in prov.calls] == [REQUIRED, REQUIRED]
        del first
        gc.collect()
        await asyncio.sleep(0)
        assert reported == []
    finally:
        loop.set_exception_handler(previous)


async def test_a_failing_fetch_reaches_its_waiters():
    import asyncio

    prov = GatedProvider(fail_once=True)
    cache = MarketDataCache(provider=prov)
    a = asyncio.create_task(cache.get(["A"], "1d"))
    await _entered(prov)
    b = asyncio.create_task(cache.get(["A"], "1d"))
    await asyncio.sleep(0.02)
    prov.gate.set()
    for t in (a, b):
        with pytest.raises(RuntimeError, match="backend down"):
            await t
    assert len(prov.calls) == 1 and ("A", "1d") not in cache._cache
    assert (await cache.get(["A"], "1d"))["A"] is not None


async def test_cache_built_without_init_still_works():
    cache = MarketDataCache.__new__(MarketDataCache)
    cache._cache = {("A", "1d"): pd.DataFrame()}
    cache._provider = type("P", (), {"fetch": lambda self, c, b, f: ({k: None for k in c}, [])})()
    assert (await cache.get(["A"], "1d"))["A"].empty
    assert (await cache.get(["A"], "1d", min_bars=400))["A"] is None


# ------------------------------------------------------------------ graph-level budget (run_agent)


async def _agent(monkeypatch, args, *, owned, budget, name="get_trend_brief", max_calls=1_000_000):
    results, calls = await _agent_rounds(monkeypatch, [args], owned=owned, budget=budget, name=name,
                                         max_calls=max_calls)
    return results[0], calls


async def _agent_rounds(monkeypatch, rounds, *, owned, budget, name="get_trend_brief", max_calls=1_000_000):
    """One tool call per model round, ``rounds`` in order; every tool result and the cache calls."""
    from langchain_core.messages import AIMessage, AIMessageChunk

    import app.services.ai_insight.graph as graph_mod
    from app.services.ai_insight import agent as agent_mod

    class OneCall:
        def __init__(self):
            self.n = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.n += 1
            if self.n <= len(rounds):
                return AIMessage(content="", tool_calls=[{"name": name, "args": rounds[self.n - 1],
                                                          "id": f"t{self.n}"}])
            return AIMessage(content="ok")

        async def astream(self, messages):
            yield AIMessageChunk(content="结论")

    model = OneCall()
    monkeypatch.setattr(graph_mod, "make_chat_model", lambda *a, **k: model)
    cache = FakeCache({c: load_bars() for c in owned})
    provider = type("P", (), {"protocol": "openai", "model": "m", "temperature": 0.5, "system_prompt": ""})()
    events = [e async for e in agent_mod.run_agent(
        provider=provider, owned=owned, cache=cache, messages=[{"role": "user", "content": "趋势"}],
        max_tool_rounds=len(rounds) + 1, tool_timeout=5.0, max_tokens=256, max_codes_across_calls=budget,
        max_total_tool_calls=max_calls,
    )]
    return [e["data"]["result"] for e in events if e["event"] == "tool_result"], cache.calls


@pytest.mark.parametrize("args", [{}, {"codes": []}, {"codes": ["A", "B"]}])
async def test_graph_charges_the_effective_code_count(monkeypatch, args):
    result, calls = await _agent(monkeypatch, args, owned={"A": "a", "B": "b"}, budget=1)
    assert "code budget" in result["error"] and calls == []
    result, calls = await _agent(monkeypatch, args, owned={"A": "a", "B": "b"}, budget=2)
    assert set(result["results"]) == {"A", "B"} and len(calls) == 1


async def test_graph_charges_the_trimmed_owned_scope(monkeypatch):
    owned = {f"C{i}": "" for i in range(13)}
    result, _ = await _agent(monkeypatch, {}, owned=owned, budget=10)
    assert len(result["results"]) == 10 and result["omitted_codes"] == 3


@pytest.mark.parametrize("args", [{"freq": "2h"}, {"profile": ""}, {"codes": [123]}, {"codes": None},
                                  {"profile": None}, {"recent": None}])
async def test_graph_reports_bad_arguments_without_fetching(monkeypatch, args):
    result, calls = await _agent(monkeypatch, args, owned={"A": "a"}, budget=10)
    assert isinstance(result.get("error"), str) and calls == []


# ------------------------------------------------------------------ argument and size guards


@pytest.mark.parametrize("kwargs", [
    {"freq": "2h"}, {"profile": ""}, {"codes": [123]}, {"codes": ["A", None]}, {"codes": "A"},
    {"codes": ["x" * 33]}, {"codes": ["A B"]}, {"codes": ["A\n"]}, {"codes": ["x" * 9000]},
])
async def test_invalid_arguments_raise_before_any_fetch(kwargs):
    ctx = _ctx(["A"])
    with pytest.raises(ToolError) as err:
        await _get_trend_brief(ctx, **kwargs)
    assert len(str(err.value)) < 300 and ctx.cache.calls == []


async def test_code_shapes_accepted():
    codes = ["510300", "000300.SH", "IF2412", "cn:AU_main", "沪深300"]
    out = await _get_trend_brief(_ctx(codes), codes=codes)
    assert set(out["results"]) == set(codes)


async def test_long_names_and_errors_are_clipped_and_the_whole_output_is_bounded():
    codes = [f"C{i}" for i in range(10)]
    owned = {c: "名" * 500 for c in codes}
    frames = {c: pd.DataFrame({"open": [1.0]}, index=pd.DatetimeIndex(["2024-01-02"])) for c in codes}
    ctx = ToolContext(owned=owned, cache=FakeCache(frames))
    out = await _get_trend_brief(ctx)
    for res in out["results"].values():
        assert res["status"] == "error" and len(res["name"]) <= 40 and len(res["error"]) <= 200
    assert len(json.dumps(out, ensure_ascii=False)) <= MAX_OUTPUT_CHARS


async def test_output_still_over_budget_at_labels_raises(monkeypatch):
    import app.services.ai_insight.tools.trend as trend_mod

    monkeypatch.setattr(trend_mod, "MAX_OUTPUT_CHARS", 300)
    with pytest.raises(ToolError, match="fewer codes"):
        await _get_trend_brief(_ctx(["A"]))


async def test_omitted_codes_counted_inside_the_size_check(monkeypatch):
    import app.services.ai_insight.tools.trend as trend_mod

    codes = [f"C{i}" for i in range(13)]
    sizes = []
    real = trend_mod._size
    monkeypatch.setattr(trend_mod, "_size", lambda out: sizes.append("omitted_codes" in out) or real(out))
    await _get_trend_brief(_ctx(codes))
    assert sizes and all(sizes)


# ------------------------------------------------------------------ one malformed frame never fails the batch


async def test_bad_frame_and_good_frame_in_one_batch():
    good = load_bars()
    dup = pd.concat([good[["open"]], good], axis=1)           # two "open" columns
    frames = {"GOOD": good, "DUP": dup, "STR": "not a frame", "TXT": good.assign(close="x")}
    ctx = ToolContext(owned={c: "" for c in frames}, cache=FakeCache(frames))
    out = await _get_trend_brief(ctx)
    assert out["results"]["GOOD"]["status"] == "ok"
    for code in ("DUP", "STR"):
        assert out["results"][code]["status"] == "error", code
    assert "repeats" in out["results"]["DUP"]["error"]
    assert out["results"]["TXT"]["status"] == "no_data"        # non-numeric prices are missing bars


# ------------------------------------------------------------------ r2: strict counts, dedupe, null, bounds


@pytest.mark.parametrize("bad", [lambda c, a: -1, lambda c, a: 0.8, lambda c, a: True, lambda c, a: None,
                                 lambda c, a: 1 / 0, lambda c, a: "2"])
async def test_graph_refuses_a_call_whose_count_is_invalid(monkeypatch, bad):
    from dataclasses import replace

    monkeypatch.setitem(REGISTRY, "get_trend_brief", replace(REGISTRY["get_trend_brief"], count_codes=bad))
    result, calls = await _agent(monkeypatch, {}, owned={"A": "a", "B": "b"}, budget=1)
    assert result == {"error": "could not count the instruments of this call; call refused"} and calls == []


async def test_graph_checks_the_call_cap_before_counting(monkeypatch):
    from dataclasses import replace

    seen = []
    monkeypatch.setitem(REGISTRY, "get_trend_brief", replace(
        REGISTRY["get_trend_brief"], count_codes=lambda c, a: seen.append(a) or 1))
    result, calls = await _agent(monkeypatch, {}, owned={"A": "a"}, budget=10, max_calls=0)
    assert "tool-call budget" in result["error"] and seen == [] and calls == []


async def test_graph_old_tool_without_callback_keeps_the_argument_length(monkeypatch):
    assert REGISTRY["analyze_range"].count_codes is None
    result, _ = await _agent(monkeypatch, {"codes": ["A", "B"]}, owned={"A": "a", "B": "b"}, budget=1,
                             name="analyze_range")
    assert "code budget" in result["error"]


async def test_graph_charges_deduplicated_codes(monkeypatch):
    result, calls = await _agent(monkeypatch, {"codes": ["A", "A"]}, owned={"A": "a"}, budget=1)
    assert set(result["results"]) == {"A"} and calls == [(["A"], "1d", REQUIRED)]
    result, calls = await _agent(monkeypatch, {"codes": ["A", "A", "B"]}, owned={"A": "a", "B": "b"}, budget=1)
    assert "code budget" in result["error"] and calls == []
    result, calls = await _agent(monkeypatch, {"codes": ["A", "A", "B"]}, owned={"A": "a", "B": "b"}, budget=2)
    assert set(result["results"]) == {"A", "B"} and calls == [(["A", "B"], "1d", REQUIRED)]


async def test_graph_checks_max_items_on_the_raw_list(monkeypatch):
    result, calls = await _agent(monkeypatch, {"codes": ["A"] * 11}, owned={"A": "a"}, budget=10)
    assert "at most 10 codes" in result["error"] and calls == []


@pytest.mark.parametrize("key", ["codes", "profile", "recent"])
async def test_explicit_null_is_rejected(key):
    ctx = _ctx(["A"])
    with pytest.raises(ToolError):
        await _get_trend_brief(ctx, **{key: None})
    assert ctx.cache.calls == []


async def test_empty_codes_still_means_owned():
    ctx = _ctx(["A", "B"])
    out = await _get_trend_brief(ctx, codes=[])
    assert set(out["results"]) == {"A", "B"}


def _wire(out) -> int:
    return len(json.dumps(out, ensure_ascii=False))


@pytest.mark.parametrize("args", [
    {"profile": "x" * 9000}, {"profile": "\u0000" * 9000}, {"codes": ["x" * 9000]},
    {"codes": ["A"], "y" * 9000: 1}, {"recent": "9" * 9000}, {"codes": "x" * 9000},
])
async def test_execute_tool_bounds_argument_errors(args):
    from app.services.ai_insight.graph import execute_tool

    ctx = _ctx(["A"])
    out = await execute_tool("get_trend_brief", args, ctx, 5.0)
    assert set(out) == {"error"} and _wire(out) <= 400 and ctx.cache.calls == []
    assert "x" * 30 not in out["error"] and "y" * 30 not in out["error"]
    if "profile" in args:
        assert "allowed: default, d1_default" in out["error"]


async def test_execute_tool_bounds_a_downgraded_result_with_omitted_codes(monkeypatch):
    import app.services.ai_insight.tools.trend as trend_mod
    from app.services.ai_insight.graph import execute_tool

    codes = [f"C{i}" for i in range(13)]
    owned = {c: "名" * 500 for c in codes}
    out = await execute_tool("get_trend_brief", {}, _ctx(codes, owned=owned), 5.0)
    size = _wire(out)
    assert out["omitted_codes"] == 3 and out["truncated"] is True and out["detail"] == "labels"
    monkeypatch.setattr(trend_mod, "MAX_OUTPUT_CHARS", size)          # fits exactly, omitted_codes included
    assert _wire(await execute_tool("get_trend_brief", {}, _ctx(codes, owned=owned), 5.0)) == size
    monkeypatch.setattr(trend_mod, "MAX_OUTPUT_CHARS", size - 1)
    out = await execute_tool("get_trend_brief", {}, _ctx(codes, owned=owned), 5.0)
    assert set(out) == {"error"} and _wire(out) < 200


async def test_execute_tool_downgrades_within_the_bound(monkeypatch):
    import app.services.ai_insight.tools.trend as trend_mod
    from app.services.ai_insight.graph import execute_tool

    codes = [f"C{i}" for i in range(2)]
    full = await execute_tool("get_trend_brief", {"codes": codes, "recent": 15}, _ctx(codes), 5.0)
    assert full["detail"] == "full"
    monkeypatch.setattr(trend_mod, "MAX_OUTPUT_CHARS", _wire(full) - 1)
    out = await execute_tool("get_trend_brief", {"codes": codes, "recent": 15}, _ctx(codes), 5.0)
    assert out["detail"] == "compact" and out["truncated"] is True and _wire(out) < _wire(full)


async def test_execute_tool_bounds_per_code_errors_and_the_labels_overflow(monkeypatch):
    import app.services.ai_insight.tools.trend as trend_mod
    from app.services.ai_insight.graph import execute_tool

    codes = [f"C{i}" for i in range(10)]
    frames = {c: pd.DataFrame({"open": [1.0]}, index=pd.DatetimeIndex(["2024-01-02"])) for c in codes}
    ctx = ToolContext(owned={c: "名\u0001" * 500 for c in codes}, cache=FakeCache(frames))
    out = await execute_tool("get_trend_brief", {}, ctx, 5.0)
    assert _wire(out) <= MAX_OUTPUT_CHARS
    monkeypatch.setattr(trend_mod, "MAX_OUTPUT_CHARS", 200)
    out = await execute_tool("get_trend_brief", {}, ctx, 5.0)
    assert set(out) == {"error"} and _wire(out) <= 200


# ---------------------------------------------------------------------------------------- round 3
async def test_aclose_cancels_fetches_whose_executor_work_has_not_started():
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(pool)
    release = threading.Event()
    try:
        pool.submit(release.wait, 5)                          # the only worker is busy
        prov = DepthProvider()
        cache = MarketDataCache(provider=prov)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(cache.get(["A"], "1d"), 0.02)  # the tool timed out
        assert cache._inflight                                # the shared fetch is still queued
        await cache.aclose()                                  # the request ends
        assert cache._inflight == {}
        release.set()
        await loop.run_in_executor(None, lambda: None)        # the worker drained its queue
        assert prov.calls == []
        with pytest.raises(RuntimeError, match="closed"):
            await cache.get(["A"], "1d")
    finally:
        release.set()
        pool.shutdown(wait=True)


async def test_tool_timeout_in_the_same_request_retry_reuses_the_fetch():
    import asyncio

    prov = GatedProvider()
    ctx = ToolContext(owned={"A": "甲"}, cache=MarketDataCache(provider=prov))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(_get_trend_brief(ctx, codes=["A"]), 0.05)
    retry = asyncio.create_task(_get_trend_brief(ctx, codes=["A"]))
    await asyncio.sleep(0.05)
    prov.gate.set()
    out = await retry
    assert out["results"]["A"]["status"] == "ok"
    assert [c[1] for c in prov.calls] == [REQUIRED]           # one provider call for both attempts


async def test_task_cancelled_before_its_first_step_is_respawned():
    import asyncio

    prov = DepthProvider()
    cache = MarketDataCache(provider=prov)
    getter = asyncio.create_task(cache.get(["A"], "1d"))
    await asyncio.sleep(0)                                    # getter spawned the fetch, which has not run
    (fetch,) = set(cache._inflight.values())
    fetch.cancel()
    got = (await getter)["A"]
    assert fetch.cancelled() and got is not None
    assert [c[1] for c in prov.calls] == [FETCH_BARS] and cache._inflight == {}
    assert (await cache.get(["A"], "1d"))["A"] is got


async def test_eager_task_synchronous_failure_does_not_poison_the_key():
    import asyncio

    loop = asyncio.get_running_loop()
    reported = []
    handler, factory = loop.get_exception_handler(), loop.get_task_factory()
    loop.set_exception_handler(lambda lp, ctx: reported.append(ctx))
    loop.set_task_factory(asyncio.eager_task_factory)
    real = loop.run_in_executor
    failures = iter([RuntimeError("executor down")])

    def run_in_executor(executor, fn, *args):
        exc = next(failures, None)
        if exc is not None:
            raise exc                                         # before the fetch's first await
        return real(executor, fn, *args)

    loop.run_in_executor = run_in_executor
    try:
        prov = DepthProvider()
        cache = MarketDataCache(provider=prov)
        with pytest.raises(RuntimeError, match="executor down"):
            await cache.get(["A"], "1d", min_bars=REQUIRED)
        await asyncio.sleep(0)                                # done callbacks ran
        assert cache._inflight == {}
        got = (await cache.get(["A"], "1d", min_bars=REQUIRED))["A"]
        assert got is not None and [c[1] for c in prov.calls] == [REQUIRED]
        assert reported == []
    finally:
        del loop.run_in_executor
        loop.set_task_factory(factory)
        loop.set_exception_handler(handler)


# ------------------------------------------------------------- independent review (Gemini) phase 1
def test_count_codes_is_zero_whenever_the_executor_would_reject():
    from app.services.ai_insight.tools.trend import _count_codes

    ctx = ToolContext(owned={f"C{i}": f"N{i}" for i in range(8)}, cache=None)
    assert _count_codes(ctx, {"recent": 99}) == 0
    assert _count_codes(ctx, {"freq": "2h"}) == 0
    assert _count_codes(ctx, {"profile": "bad", "codes": ["A", "B", "C"]}) == 0
    assert _count_codes(ctx, {"recent": True}) == 0
    assert _count_codes(ctx, {}) == 8 and _count_codes(ctx, {"codes": ["A", "A", "B"], "recent": 3}) == 2


async def test_count_codes_and_executor_share_one_argument_check(monkeypatch):
    from dataclasses import replace

    import app.services.ai_insight.tools.trend as trend_mod

    monkeypatch.setattr(trend_mod, "_profile", lambda value: replace(resolve_profile("default"), freq=None))
    ctx = _ctx(["A"])
    assert trend_mod._count_codes(ctx, {}) == 0
    with pytest.raises(ToolError, match="no bar period"):
        await _get_trend_brief(ctx)


async def test_graph_bad_arguments_never_trip_the_code_cap(monkeypatch):
    owned = {f"C{i}": "" for i in range(10)}
    result, calls = await _agent(monkeypatch, {"recent": 99}, owned=owned, budget=5)
    assert "recent" in result["error"] and "code budget" not in result["error"] and calls == []


async def test_graph_rejected_call_spends_no_code_budget(monkeypatch):
    owned = {f"C{i}": "" for i in range(8)}
    (bad, good), calls = await _agent_rounds(monkeypatch, [{"recent": 20}, {"recent": 10}],
                                             owned=owned, budget=10)
    assert "recent" in bad["error"]
    assert "error" not in good and len(good["results"]) == 8 and len(calls) == 1
