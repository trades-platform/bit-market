"""AgentSummarizer, presets/limits and build_spec (stage 2b). Offline: no herdr, no agent CLI.

The summarizer is driven through its discussion factory (a fake ``run``/``cancel`` object); the
tests needing real ``polyagent`` types (build_spec, a scripted ``Discussion``) skip without it.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from app.services.strategy.momentum.errors import ConfigurationError
from app.services.trend_insight import Subject, bars_from_kline, compute, label, make_brief, resolve_profile
from app.services.trend_insight import agent as P
from app.services.trend_insight.agent import (
    AGENT_ROLES,
    AgentLimits,
    AgentPreset,
    AgentSeat,
    AgentSummarizer,
    validate_preset,
)
from tests.services.trend_insight.helpers import load_bars

LIMITS = AgentLimits(enabled=True)
COPILOT = {"kind": "copilot"}
CLAUDE = {"kind": "claude", "provider_id": 7, "base_url": "https://llm.example.com", "model": "claude-x"}


def preset_data(**over):
    data = {"id": "deep", "label": "深度讨论", "coordinator": COPILOT,
            "roles": [{"name": n, "agent": COPILOT} for n in ("trend", "risk", "skeptic")]}
    return data | over


PRESET = AgentPreset.from_mapping(preset_data())


@pytest.fixture(autouse=True)
def _fresh_settings_agent_config():
    """``validate_agent_config`` fills the process-wide Settings cache; never let a test's
    patched Settings outlive it (later tests in the worker read the real Settings)."""
    from app.services import trend_agent

    yield
    trend_agent.settings_agent_config.cache_clear()


@pytest.fixture(scope="module")
def brief():
    frame = compute(bars_from_kline(load_bars()), resolve_profile("default"))
    return make_brief(frame, label(frame), subject=Subject("000300", "沪深300"))


def good_summary(brief, **over):
    pct = brief.latest["slope20"]["pct"]
    data = {"stance": brief.labels.direction, "headline": "趋势延续",
            "body": f"20根斜率位于 {pct}% 分位。", "dissent": "质疑者认为证据不足。"}
    return data | over


def record(status="completed", summary=None, end_reason="finished", rounds=(1, 1, 2)):
    msgs = [SimpleNamespace(round=r) for r in rounds]
    return SimpleNamespace(status=status, end_reason=end_reason, summary=summary, messages=msgs)


class FakeDiscussion:
    def __init__(self, result=None, *, exc=None, block=False, log=None):
        self.result, self.exc, self.block = result, exc, block
        self.cancelled = threading.Event()
        self.requirement = None
        self.log = log

    def run(self, requirement):
        self.requirement = requirement
        if self.log is not None:
            self.log.append(("start", time.monotonic()))
        try:
            if self.block:
                self.cancelled.wait(5)
                return record("cancelled", end_reason="cancelled")
            if self.exc:
                raise self.exc
            return self.result
        finally:
            if self.log is not None:
                self.log.append(("end", time.monotonic()))

    def cancel(self):
        self.cancelled.set()


def summarizer(*discussions, preset=PRESET, limits=LIMITS, semaphore=None, **kw):
    """``calls`` records the private working directory each discussion was given."""
    made = list(discussions)
    calls: list[str] = []

    def factory(cwd):
        calls.append(cwd)
        return made.pop(0)

    return AgentSummarizer(preset, limits, factory, semaphore=semaphore, **kw), calls


async def _until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.01)
    return cond()


class ThreadSlot:
    """A thread-safe slot recording when it is released (the worker thread releases it)."""

    def __init__(self, value=1):
        self._sem = threading.Semaphore(value)
        self.released = threading.Event()
        self.events: list[str] = []

    async def acquire(self):
        while not self._sem.acquire(blocking=False):
            await asyncio.sleep(0.01)
        self.events.append("acquire")

    def release(self):
        self.events.append("release")
        self._sem.release()
        self.released.set()


# ---- summarize ------------------------------------------------------------------------------


async def test_completed_discussion_is_a_agent_summary_with_dissent(brief):
    d = FakeDiscussion(record(summary=good_summary(brief)))
    s, _ = summarizer(d)
    out = await s.summarize(brief)
    assert out.source == "agent" and out.model == "agent:deep"
    assert out.dissent == "质疑者认为证据不足。"
    assert out.usage == {"messages": 3, "rounds": 2}
    assert out.to_jsonable()["dissent"] == out.dissent
    assert "确定性" in d.requirement and "只读讨论" in d.requirement


async def test_empty_dissent_is_none(brief):
    s, _ = summarizer(FakeDiscussion(record(summary=good_summary(brief, dissent=""))))
    assert (await s.summarize(brief)).dissent is None


@pytest.mark.parametrize("rec,reason", [
    (record("failed", end_reason="coordinator_failed"), "discussion_failed"),
    (record("failed", end_reason="budget_exhausted"), "timeout"),
    (record("cancelled", end_reason="cancelled"), "cancelled"),
    (record("completed", summary=None), "discussion_failed"),
    (record("failed", end_reason="start_failed"), "start_failed"),
])
async def test_unfinished_discussions_fall_back(brief, rec, reason):
    s, _ = summarizer(FakeDiscussion(rec))
    out = await s.summarize(brief)
    assert (out.source, out.fallback_reason, out.model) == ("rules_fallback", reason, "agent:deep")
    assert out.headline.startswith("沪深300")  # the rules text


@pytest.mark.parametrize("over,reason", [
    ({"stance": "down_maybe"}, "stance_mismatch"),
    ({"body": "目标价 12345.67 元。"}, "unknown_number"),
    ({"headline": "一行\n两行"}, "parse_error"),
    ({"dissent": "截至05-20仍有分歧"}, "unsupported_number"),
])
async def test_summary_passes_the_llm_output_check(brief, over, reason):
    s, _ = summarizer(FakeDiscussion(record(summary=good_summary(brief, **over))))
    out = await s.summarize(brief)
    assert (out.source, out.fallback_reason) == ("rules_fallback", reason)


async def test_oversized_prompt_never_starts_a_discussion(brief):
    s, calls = summarizer(FakeDiscussion(record()), limits=AgentLimits(enabled=True, max_prompt_bytes=200))
    out = await s.summarize(brief)
    assert out.fallback_reason == "prompt_too_large" and calls == []


@pytest.mark.parametrize("exc,reason", [
    (ValueError("the requirement and the participant roles do not fit in one coordinator input"),
     "prompt_too_large"),
    (ValueError("the requirement is longer than 32768 bytes (UTF-8)"), "prompt_too_large"),
    (RuntimeError("herdr went away"), "discussion_failed"),
])
async def test_a_raising_discussion_falls_back(brief, exc, reason):
    s, _ = summarizer(FakeDiscussion(exc=exc))
    assert (await s.summarize(brief)).fallback_reason == reason


async def test_timeout_cancels_and_the_slot_is_held_until_the_thread_ends(brief, monkeypatch):
    monkeypatch.setattr(P, "agent_budget", lambda preset: 0.2)
    d = FakeDiscussion(block=True)
    slot = ThreadSlot()
    s, _ = summarizer(d, semaphore=slot)
    out = await s.summarize(brief)
    assert out.fallback_reason == "timeout" and d.cancelled.is_set()
    assert await asyncio.to_thread(slot.released.wait, 5)  # freed by the worker's end, not before


async def test_caller_cancellation_cancels_the_discussion(brief):
    d = FakeDiscussion(block=True)
    s, _ = summarizer(d)
    task = asyncio.create_task(s.summarize(brief))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert d.cancelled.wait(2)


async def test_max_concurrent_serialises_discussions(brief):
    log: list = []

    class Slow(FakeDiscussion):
        def run(self, requirement):
            time.sleep(0.05)
            return super().run(requirement)

    ds = [Slow(record(summary=good_summary(brief)), log=log) for _ in range(3)]
    s, _ = summarizer(*ds)
    outs = await asyncio.gather(*(s.summarize(brief) for _ in range(3)))
    assert [o.source for o in outs] == ["agent"] * 3
    depth = peak = 0
    for kind, _ in sorted(log, key=lambda e: e[1]):
        depth += 1 if kind == "start" else -1
        peak = max(peak, depth)
    assert peak == 1


# ---- presets and limits ---------------------------------------------------------------------


WIDE = AgentLimits(enabled=True, max_total_timeout=86400, max_summary_timeout=86400)
_PIN = "coordinator: a claude agent pins its provider's `base_url` ("


def _url(base_url):
    return {"coordinator": CLAUDE | {"base_url": base_url}}


@pytest.mark.parametrize("over,message,limits", [
    ({"roles": [{"name": f"r{i}", "label": "x", "focus": "y", "agent": COPILOT} for i in range(5)]},
     "exceed max_roles", LIMITS),
    ({"max_rounds": 9}, "max_rounds=9 exceeds", LIMITS),
    ({"total_timeout": 5000}, "total_timeout=5000s exceeds", LIMITS),
    ({"turn_timeout": 0}, "turn_timeout must be a positive", LIMITS),
    ({"turn_timeout": float("nan")}, "turn_timeout must be a positive, finite", LIMITS),
    ({"start_timeout": 2}, "start_timeout must be in (3, 300]", LIMITS),
    ({"coordinator": {"kind": "codex"}}, "kind 'codex' is not allowed", LIMITS),
    ({"coordinator": CLAUDE}, "kind 'claude' is not allowed",
     AgentLimits(enabled=True, allowed_kinds=frozenset({"copilot"}))),
    ({"coordinator": {"kind": "claude"}}, "needs `provider_id`", LIMITS),
    ({"coordinator": {"kind": "copilot", "provider_id": 3}}, "only claude agents", LIMITS),
    ({"coordinator": {"kind": "copilot", "base_url": "https://x"}}, "only claude agents take a `base_url`", LIMITS),
    ({"coordinator": {"kind": "copilot", "model": "m; rm -rf"}}, "invalid model name", LIMITS),
    ({"roles": [{"name": "Coordinator", "label": "x", "focus": "y", "agent": COPILOT}]}, "the name must match",
     LIMITS),
    ({"roles": [{"name": "trend", "agent": COPILOT}, {"name": "trend", "agent": COPILOT}]}, "used twice", LIMITS),
    ({"roles": []}, "at least one role", LIMITS),
    ({"id": "Bad Id"}, "must match", LIMITS),
    # claude seats pin their provider's address and model, by polyagent's base_url rule
    ({"coordinator": {"kind": "claude", "provider_id": 7}}, "pins its provider's `base_url`", LIMITS),
    ({"coordinator": {"kind": "claude", "provider_id": 7, "base_url": "https://x"}}, "pins its provider's `model`",
     LIMITS),
    (_url("https://user:pw@llm.example.com"), _PIN + "an http(s) URL without user info", LIMITS),
    (_url("https://@llm.example.com"), _PIN + "an http(s) URL without user info", LIMITS),
    (_url("https://llm.example.com/v1?key=1"), _PIN + "an http(s) URL without a query", LIMITS),
    (_url("https://llm.example.com/v1?"), _PIN + "an http(s) URL without a query", LIMITS),
    (_url("https://llm.example.com/v1#frag"), _PIN + "an http(s) URL without a fragment", LIMITS),
    (_url("https:///v1"), _PIN + "an http(s) URL", LIMITS),
    (_url("ftp://llm.example.com"), _PIN + "an http(s) URL", LIMITS),
    (_url("https://llm.example.com/a b"), _PIN + "an http(s) URL", LIMITS),
    (_url("https://[::1"), _PIN + "a well-formed", LIMITS),
    # seconds are range-checked before any conversion (no OverflowError); the whole budget is bounded
    ({"total_timeout": 10**1000}, "total_timeout must be a positive, finite", WIDE),
    ({"start_timeout": 10**1000}, "start_timeout must be in (3, 300]", WIDE),
    ({"total_timeout": 3000, "summary_timeout": 900}, "exceeds 3600s", WIDE),
])
def test_validate_preset_rejects(over, message, limits):
    preset = AgentPreset.from_mapping(preset_data(**over))
    with pytest.raises(ConfigurationError, match=re.escape(message)) as info:
        validate_preset(preset, limits)
    assert str(info.value).startswith(f"invalid agent preset {preset.id!r}")


@pytest.mark.parametrize("over,limits", [
    ({}, LIMITS),
    ({"coordinator": CLAUDE | {"base_url": "http://10.0.0.5:8080/anthropic"}}, LIMITS),
    ({"total_timeout": 3000, "summary_timeout": 200}, WIDE),  # the budget ceiling is inclusive
])
def test_validate_preset_accepts(over, limits):
    preset = AgentPreset.from_mapping(preset_data(**over))
    validate_preset(preset, limits)
    assert P.agent_budget(preset) <= P.MAX_AGENT_BUDGET_S


def test_default_roles_fill_label_and_focus():
    assert [r.name for r in PRESET.roles] == ["trend", "risk", "skeptic"]
    assert PRESET.roles[1].label == AGENT_ROLES["risk"].label == "风控派"


@pytest.mark.parametrize("data,message", [
    (preset_data(cwd="/srv"), "unknown keys"),
    (preset_data(coordinator={"kind": "copilot", "env": {"X": "1"}}), "unknown keys"),
    (preset_data(roles=[{"name": "custom", "agent": COPILOT}]), "give its `label` and `focus`"),
    (preset_data(roles=[{"name": "trend"}]), "needs an `agent`"),
    ({"id": "x", "label": "x", "roles": []}, "`coordinator` is required"),
    # JSON scalar types are checked first: a named ConfigurationError, never a bare TypeError
    (preset_data(coordinator={"kind": ["copilot"]}), "agent preset 'deep' agent: `kind` must be a str"),
    (preset_data(coordinator=CLAUDE | {"provider_id": "7"}), "agent preset 'deep' agent: `provider_id` must be a int"),
    (preset_data(coordinator=CLAUDE | {"provider_id": True}), "agent preset 'deep' agent: `provider_id` must be a int"),
    (preset_data(enabled="yes"), "agent preset 'deep': `enabled` must be a bool"),
    (preset_data(max_rounds=2.0), "agent preset 'deep': `max_rounds` must be a int"),
    (preset_data(total_timeout="600"), "agent preset 'deep': `total_timeout` must be a number"),
    (preset_data(roles=[{"name": {"x": 1}, "agent": COPILOT}]), "agent preset 'deep' role: `name` must be a str"),
])
def test_preset_parsing_rejects(data, message):
    with pytest.raises(ConfigurationError, match=re.escape(message)):
        AgentPreset.from_mapping(data)


@pytest.mark.parametrize("data,message", [
    ({"enable": True}, "unknown keys"),
    ({"allowed_kinds": ["copilot", "codex"]}, "not agent kinds"),
    ({"allowed_kinds": [["copilot"]]}, "list of agent kind strings"),
    ({"max_roles": 0}, "max_roles must be a positive"),
    ({"max_job_discussions": True}, "max_job_discussions must be a positive"),
    ({"max_job_discussions": 101}, "max_job_discussions must be at most"),
    ({"max_user_inflight": 5}, "max_user_inflight must be at most"),
    ({"max_prompt_bytes": 32769}, "at most 32768"),
    ({"max_turn_timeout": float("nan")}, "max_turn_timeout must be a positive, finite"),
    ({"max_total_timeout": 10**1000}, "max_total_timeout must be a positive, finite"),
    ({"job_slot_wait_s": -1}, "job_slot_wait_s must be a positive, finite"),
])
def test_limits_parsing_rejects(data, message):
    with pytest.raises(ConfigurationError, match=re.escape(message)):
        AgentLimits.from_mapping(data)


def test_limits_caps_are_inclusive():
    limits = AgentLimits.from_mapping({"max_prompt_bytes": 32768, "max_job_discussions": 100, "max_user_inflight": 4})
    assert (limits.max_prompt_bytes, limits.max_job_discussions, limits.max_user_inflight) == (32768, 100, 4)


def test_template_forbids_repeating_the_name_and_code():
    assert "不要复述标的名称与代码" in P.TREND_TEMPLATE["instructions"]


def test_missing_polyagent_is_a_configuration_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "polyagent", None)
    with pytest.raises(ConfigurationError, match="uv sync --extra agent"):
        P.polyagent_module()
    with pytest.raises(ConfigurationError, match="uv sync --extra agent"):
        AgentSummarizer.from_preset(object(), PRESET, LIMITS, {})


# ---- real polyagent types -------------------------------------------------------------------


def provider(protocol="anthropic", api_key="sk-test-123", base_url="https://llm.example.com", model="claude-x"):
    return SimpleNamespace(id=7, name="anth", protocol=protocol, base_url=base_url,
                           api_key=api_key, model=model)


PINNED = AgentSeat("claude", model="claude-x", provider_id=7, base_url="https://llm.example.com")


def test_build_spec_is_always_read_only():
    pa = pytest.importorskip("polyagent")
    spec = P.build_spec(AgentSeat("copilot", model="gpt-5"), None)
    assert spec.policy == pa.ToolPolicy.READ_ONLY and spec.kind == "copilot"
    claude = P.build_spec(PINNED, provider(base_url="https://llm.example.com/"))  # the pinned address
    assert claude.policy == pa.ToolPolicy.READ_ONLY and claude.provider is not None
    assert "sk-test-123" not in repr(claude)


@pytest.mark.parametrize("agent,prov,kw,message", [
    (AgentSeat("codex"), None, {}, "not allowed"),
    (PINNED, provider(), {"allowed_kinds": frozenset({"copilot"})}, "not allowed"),
    (PINNED, None, {}, "needs an enabled LLM provider"),
    (PINNED, provider("openai"), {}, "anthropic-protocol"),
    (PINNED, provider(api_key=""), {}, "no API key"),
    (PINNED, provider(base_url="https://evil.example.net"), {}, "base_url differ"),
    (AgentSeat("copilot"), provider(), {}, "only claude"),
])
def test_build_spec_rejects(agent, prov, kw, message):
    pytest.importorskip("polyagent")
    with pytest.raises(ConfigurationError, match=message):
        P.build_spec(agent, prov, **kw)


def _action(obj):
    return f"ok\n```json\n{json.dumps(obj, ensure_ascii=False)}\n```"


class ScriptedFactory:
    """A polyagent AgentFactory whose agents answer from scripts (no herdr, no CLI)."""

    def __init__(self, coordinator_script, cwd_seen):
        self.script, self.cwd_seen, self.policies = list(coordinator_script), cwd_seen, []
        self.modes: set[int] = set()

    def start(self, spec, cwd, name=None, start_timeout=60, *, _discussion_id=None, _default_policy=None):
        import os

        from polyagent.agent import Reply

        self.cwd_seen.append(cwd)
        self.modes.add(os.stat(cwd).st_mode & 0o777)
        self.policies.append((spec.policy, _default_policy))
        coordinator = name.startswith("coordinator")
        script = self.script

        class Agent:
            def ask_reply(self, text, timeout, cancel=None):
                reply = script.pop(0) if coordinator else "从指标看方向成立。"
                return Reply(text=reply, source="session_log", duration=0.01)

            def interrupt(self):
                pass

            def close(self):
                pass

        return Agent()


async def test_scripted_discussion_end_to_end(brief, tmp_path):
    pytest.importorskip("polyagent")
    script = [
        _action({"action": "brief", "brief": {"goal": "趋势小结", "constraints": [], "assumptions": [],
                                              "acceptance_criteria": []}}),
        _action({"action": "dispatch", "assignments": [{"to": "trend", "question": "方向依据？"}]}),
        _action({"action": "finish", "reason": "够了"}),
        _action({"action": "summary", "summary": good_summary(brief)}),
    ]
    seen: list = []
    factory = ScriptedFactory(script, seen)
    preset = AgentPreset.from_mapping(preset_data(roles=[{"name": "trend", "agent": COPILOT}]))
    s = AgentSummarizer.from_preset(factory, preset, LIMITS, {}, tmp_root=str(tmp_path))
    out = await s.summarize(brief)
    assert (out.source, out.fallback_reason, out.dissent) == ("agent", None, "质疑者认为证据不足。")
    assert len(set(seen)) == 1 and seen[0].startswith(str(tmp_path / "bit-market-agent-"))
    assert factory.modes == {0o700}  # private ...
    assert await _until(lambda: not list(tmp_path.iterdir()))  # ... and removed once the worker ends
    assert {p for pair in factory.policies for p in pair} == {"read_only"}


async def test_scripted_single_agent_discussion_end_to_end(brief, tmp_path):
    """The default shape: the shorthand's coordinator plus its one ``analyst`` member."""
    pytest.importorskip("polyagent")
    script = [
        _action({"action": "brief", "brief": {"goal": "趋势小结", "constraints": [], "assumptions": [],
                                              "acceptance_criteria": []}}),
        _action({"action": "dispatch", "assignments": [{"to": "analyst", "question": "方向依据？"}]}),
        _action({"action": "finish", "reason": "够了"}),
        _action({"action": "summary", "summary": good_summary(brief)}),
    ]
    factory = ScriptedFactory(script, [])
    preset = AgentPreset.from_mapping({"agent": COPILOT})
    s = AgentSummarizer.from_preset(factory, preset, LIMITS, {}, tmp_root=str(tmp_path))
    out = await s.summarize(brief)
    assert (out.source, out.fallback_reason, out.model) == ("agent", None, "agent:default")


def test_from_preset_rejects_an_unusable_provider():
    pytest.importorskip("polyagent")
    preset = AgentPreset.from_mapping(preset_data(coordinator=CLAUDE | {"provider_id": 9}))
    with pytest.raises(ConfigurationError, match="needs an enabled LLM provider"):
        AgentSummarizer.from_preset(object(), preset, LIMITS, {9: None})


# ---- settings -> config (the startup check) -------------------------------------------------


def _settings(**over):
    from app.core.config import Settings

    return Settings(**over)


def test_default_settings_have_no_usable_agent():
    from app.services.trend_agent import parse_agent_config

    config = parse_agent_config(_settings())
    assert config.presets == {} and config.usable() == [] and config.limits.enabled is False


def test_settings_presets_are_parsed_and_gated_by_the_switch():
    from app.services.trend_agent import parse_agent_config

    off = parse_agent_config(_settings(trend_agent_presets=[preset_data()]))
    assert list(off.presets) == ["deep"] and off.usable() == []
    on = parse_agent_config(_settings(trend_agent_limits={"enabled": True},
                                      trend_agent_presets=[preset_data(), preset_data(id="off", enabled=False),
                                                           preset_data(id="three", max_rounds=3)]))
    assert [p.id for p in on.usable()] == ["deep", "three"]


@pytest.mark.parametrize("over,message", [
    ({"trend_agent_presets": [preset_data(max_rounds=4)]}, "max_rounds=4 exceeds the limit 3"),
    ({"trend_agent_presets": [preset_data(), preset_data()]}, "used twice"),
    ({"trend_agent_limits": {"max_roles": "many"}}, "max_roles"),
    ({"trend_agent_session": "default"}, "trend_agent_session"),
    ({"trend_agent_session": "-x"}, "trend_agent_session"),
    ({"trend_agent_queue_wait_s": float("inf")}, "trend_agent_queue_wait_s"),
    ({"trend_agent_queue_wait_s": 600}, "trend_agent_queue_wait_s"),
    ({"trend_agent_admins": [""]}, "trend_agent_admins"),
])
def test_an_invalid_config_fails_the_startup_check(over, message):
    from app.services.trend_agent import parse_agent_config

    with pytest.raises(ConfigurationError, match=message):
        parse_agent_config(_settings(**over))


def test_settings_read_the_presets_from_the_environment(monkeypatch):
    monkeypatch.setenv("TREND_AGENT_PRESETS", json.dumps([preset_data()]))
    monkeypatch.setenv("TREND_AGENT_LIMITS", '{"enabled": true}')
    from app.services.trend_agent import parse_agent_config

    assert [p.id for p in parse_agent_config(_settings()).usable()] == ["deep"]


def test_deprecated_panel_env_names_are_read_and_warned_about(monkeypatch, caplog):
    from app.core import config as config_mod
    from app.services import trend_agent

    monkeypatch.setenv("TREND_PANEL_PRESETS", json.dumps([preset_data()]))
    monkeypatch.setenv("TREND_PANEL_LIMITS", '{"enabled": true}')
    monkeypatch.setenv("TREND_PANEL_ADMINS", '["alice"]')
    settings = _settings()
    assert settings.trend_agent_admins == ["alice"]
    assert [p.id for p in trend_agent.parse_agent_config(settings).usable()] == ["deep"]
    monkeypatch.setattr(config_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(trend_agent, "get_settings", lambda: settings)
    with caplog.at_level("WARNING"):
        trend_agent.validate_agent_config()
    assert "trend_agent.deprecated_settings" in caplog.text and "trend_panel_admins" in caplog.text
    # The current name wins over the deprecated one.
    monkeypatch.setenv("TREND_AGENT_ADMINS", '["bob"]')
    assert _settings().trend_agent_admins == ["bob"]


def test_restricted_defaults_by_member_count_and_can_be_overridden():
    solo = AgentPreset.from_mapping(preset_data(roles=[{"name": "trend", "agent": COPILOT}]))
    duo = AgentPreset.from_mapping(preset_data(roles=[{"name": "trend", "agent": COPILOT},
                                                      {"name": "risk", "agent": COPILOT}]))
    assert (solo.restricted, duo.restricted) == (False, True)
    opened = AgentPreset.from_mapping(preset_data(restricted=False, roles=[{"name": "trend", "agent": COPILOT},
                                                                          {"name": "risk", "agent": COPILOT}]))
    assert opened.restricted is False and opened.multi_member
    with pytest.raises(ConfigurationError, match="restricted"):
        AgentPreset.from_mapping(preset_data(restricted="yes"))


def test_the_single_agent_shorthand_is_the_default_preset():
    from app.services.trend_insight.agent import DEFAULT_PRESET_ID

    preset = AgentPreset.from_mapping({"agent": COPILOT})
    assert preset.id == DEFAULT_PRESET_ID and preset.restricted is False and preset.max_rounds == 1
    assert [r.name for r in preset.roles] == ["analyst"] and preset.coordinator == preset.roles[0].agent
    with pytest.raises(ConfigurationError):
        AgentPreset.from_mapping({"agent": COPILOT, "roles": [{"name": "trend", "agent": COPILOT}]})
    # A seat without a kind is claude, still under the claude checks.
    claude = AgentPreset.from_mapping({"agent": {k: v for k, v in CLAUDE.items() if k != "kind"}})
    assert claude.coordinator.kind == "claude" and claude.roles[0].agent.kind == "claude"
    validate_preset(claude, LIMITS)
    with pytest.raises(ConfigurationError, match="pins its provider's `base_url`"):
        validate_preset(AgentPreset.from_mapping({"agent": {"provider_id": 7}}), LIMITS)


# ---- provider pins --------------------------------------------------------------------------


def test_check_provider_pins_address_and_model_without_leaking_the_key():
    P.check_provider(PINNED, provider(base_url="https://llm.example.com/"))  # a trailing slash is the same
    for changed in (provider(base_url="https://evil.example.net"), provider(model="claude-cheap")):
        with pytest.raises(P.ProviderMismatch) as info:
            P.check_provider(PINNED, changed)
        assert "sk-test-123" not in str(info.value) and "evil" not in str(info.value)


async def test_a_provider_edited_after_construction_refuses_the_discussion(brief):
    """The rows are re-checked before every discussion; a mismatch starts nothing."""
    rows = {"current": provider()}

    async def reload():
        P.check_provider(PINNED, rows["current"])
        return lambda cwd: pytest.fail("no discussion may start")  # pragma: no cover

    s, calls = summarizer(FakeDiscussion(record(summary=good_summary(brief))), reload=reload)
    rows["current"] = provider(base_url="https://evil.example.net")
    out = await s.summarize(brief)
    assert (out.source, out.fallback_reason) == ("rules_fallback", "provider_mismatch") and calls == []

    async def gone():
        raise ConfigurationError("a claude agent needs an enabled LLM provider")

    s, calls = summarizer(FakeDiscussion(record()), reload=gone)
    assert (await s.summarize(brief)).fallback_reason == "provider_error" and calls == []


@pytest.mark.parametrize("change", ["edited", "disabled", "cancelled"])
async def test_a_queued_discussion_rechecks_the_provider_once_it_has_the_slot(brief, change):
    """The providers are read after the slot is acquired: an edit or disable made while the
    discussion waited is seen, nothing starts, and the slot is returned (also on cancellation)."""
    import asyncio

    rows = {"current": provider()}
    reads: list[str] = []

    async def reload():
        reads.append("read")
        if change == "cancelled":
            raise asyncio.CancelledError
        if rows["current"] is None:
            raise ConfigurationError("a claude agent needs an enabled LLM provider")
        P.check_provider(PINNED, rows["current"])
        return lambda cwd: pytest.fail("no discussion may start")  # pragma: no cover

    slot = P.LoopSlot(1)
    await slot.acquire()  # someone else's discussion holds the only slot
    s, calls = summarizer(FakeDiscussion(record()), semaphore=slot, reload=reload)
    task = asyncio.ensure_future(s.summarize(brief))
    await asyncio.sleep(0.01)
    assert reads == []  # still queued: nothing read yet
    rows["current"] = provider(model="claude-cheap") if change == "edited" else None
    slot.release()
    if change == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        out = await task
        assert out.fallback_reason == ("provider_mismatch" if change == "edited" else "provider_error")
    assert reads == ["read"] and calls == []
    await asyncio.wait_for(slot.acquire(), 1)  # the slot came back


@pytest.mark.parametrize("headline,body,ok", [
    ("趋" * 30, "正文。", True),
    ("趋" * 31, "正文。", False),
    ("趋势延续", "文" * 399 + "。", True),
    ("趋势延续", "文" * 400 + "。", False),
])
async def test_agent_caps_headline_and_body(brief, headline, body, ok):
    s, _ = summarizer(FakeDiscussion(record(summary=good_summary(brief, headline=headline, body=body))))
    out = await s.summarize(brief)
    assert (out.source, out.fallback_reason) == (("agent", None) if ok else ("rules_fallback", "parse_error"))


async def test_each_discussion_gets_a_private_directory_removed_afterwards(brief, tmp_path):
    import os

    modes = []

    class Look(FakeDiscussion):
        def __init__(self, cwd, *a, **k):
            super().__init__(*a, **k)
            self.cwd = cwd

        def run(self, requirement):
            modes.append(os.stat(self.cwd).st_mode & 0o777)
            assert os.listdir(self.cwd) == []
            return super().run(requirement)

    cwds = []

    def factory(cwd):
        cwds.append(cwd)
        return Look(cwd, record(summary=good_summary(brief)))

    s = AgentSummarizer(PRESET, LIMITS, factory, tmp_root=str(tmp_path))
    await s.summarize(brief)
    await s.summarize(brief)
    assert len(set(cwds)) == 2 and modes == [0o700, 0o700]
    assert await _until(lambda: not list(tmp_path.iterdir()))

    def refuse(cwd):
        cwds.append(cwd)
        raise RuntimeError("refused")

    s = AgentSummarizer(PRESET, LIMITS, refuse, tmp_root=str(tmp_path))
    assert (await s.summarize(brief)).fallback_reason == "discussion_failed"
    assert list(tmp_path.iterdir()) == []


async def test_agent_budget_covers_start_discussion_and_summary(brief, monkeypatch):
    """A run that uses its start-up time, exhausts the discussion budget and then summarises is not
    cut off at ``total_timeout``: the caller waits start + total + summary + grace."""
    monkeypatch.setattr(P, "CANCEL_GRACE_S", 0.0)
    preset = AgentPreset("deep", "x", AgentSeat("copilot"), PRESET.roles,
                         start_timeout=0.3, total_timeout=0.2, summary_timeout=0.3)
    assert P.agent_budget(preset) == pytest.approx(0.8)

    class Long(FakeDiscussion):
        def run(self, requirement):
            time.sleep(0.6)  # > total_timeout, < the whole budget
            return super().run(requirement)

    s, _ = summarizer(Long(record(summary=good_summary(brief), end_reason="budget_exhausted")), preset=preset)
    out = await s.summarize(brief)
    assert out.source == "agent"


# -- worker lifecycle: the slot is freed by the worker thread, never lost -----------------------


async def test_cleanup_runs_by_discussion_id_before_the_slot_is_freed(brief):
    slot = ThreadSlot()
    d = FakeDiscussion(record(summary=good_summary(brief)))
    d.id = "abc123"
    s, _ = summarizer(d, semaphore=slot, cleanup=lambda **kw: slot.events.append(("cleanup", kw)))
    assert (await s.summarize(brief)).source == "agent"
    assert await asyncio.to_thread(slot.released.wait, 5)
    assert slot.events == ["acquire", ("cleanup", {"discussion_id": "abc123"}), "release"]


@pytest.mark.parametrize("behaviour", ["raise", "hang"])
async def test_a_failing_or_hanging_cleanup_only_warns(brief, behaviour, caplog):
    hang = threading.Event()

    def cleanup(**kw):
        if behaviour == "raise":
            raise RuntimeError("herdr gone")
        hang.wait(5)

    slot = ThreadSlot()
    d = FakeDiscussion(record(summary=good_summary(brief)))
    d.id = "abc123"
    s, _ = summarizer(d, semaphore=slot, cleanup=cleanup, cleanup_timeout_s=0.1)
    with caplog.at_level("WARNING"):
        assert (await s.summarize(brief)).source == "agent"
        assert await asyncio.to_thread(slot.released.wait, 5)
    hang.set()
    assert "trend_agent.cleanup_" in caplog.text


async def test_a_late_exception_after_the_caller_left_is_consumed(brief, monkeypatch):
    """Timed out, then the worker raises: no "exception was never retrieved", the slot is freed."""
    import gc

    monkeypatch.setattr(P, "agent_budget", lambda preset: 0.1)
    errors: list = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, ctx: errors.append(ctx))

    class Late(FakeDiscussion):
        def run(self, requirement):
            self.cancelled.wait(5)
            raise RuntimeError("late failure")

    slot = ThreadSlot()
    s, _ = summarizer(Late(), semaphore=slot)
    assert (await s.summarize(brief)).fallback_reason == "timeout"
    assert await asyncio.to_thread(slot.released.wait, 5)
    await asyncio.sleep(0.05)
    gc.collect()
    await asyncio.sleep(0)
    assert errors == []


async def test_submit_failure_frees_the_slot_and_the_directory(brief, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    pool = ThreadPoolExecutor(1)
    pool.shutdown()
    slot = ThreadSlot()
    s, calls = summarizer(FakeDiscussion(record()), semaphore=slot, executor=pool, tmp_root=str(tmp_path))
    out = await s.summarize(brief)
    assert out.fallback_reason == "discussion_failed" and slot.events == ["acquire", "release"]
    assert len(calls) == 1 and list(tmp_path.iterdir()) == []


async def test_a_cancel_while_queued_never_runs_the_discussion(brief, tmp_path):
    """Cancelled before a worker picked it up: the job is cancelled, nothing runs, slot freed."""
    from concurrent.futures import ThreadPoolExecutor

    pool = ThreadPoolExecutor(1)
    busy = threading.Event()
    pool.submit(busy.wait, 5)
    d = FakeDiscussion(record())
    slot = ThreadSlot()
    s, _ = summarizer(d, semaphore=slot, executor=pool, tmp_root=str(tmp_path))
    task = asyncio.create_task(s.summarize(brief))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert slot.released.is_set() and d.requirement is None and list(tmp_path.iterdir()) == []
    busy.set()
    pool.shutdown()


def test_a_closed_loop_still_frees_the_slot(brief, tmp_path):
    """The caller's event loop closes mid-discussion: the worker's delivery is dropped, the slot and
    the directory are still freed, and the worker thread raises nothing."""
    thread_errors: list = []
    old_hook = threading.excepthook
    threading.excepthook = lambda args: thread_errors.append(args)
    try:
        d = FakeDiscussion(block=True)
        slot = ThreadSlot()
        s, _ = summarizer(d, semaphore=slot, tmp_root=str(tmp_path))
        loop = asyncio.new_event_loop()
        task = loop.create_task(s.summarize(brief))
        loop.run_until_complete(asyncio.sleep(0.1))
        assert not slot.released.is_set()
        loop.close()
        d.cancel()  # the discussion ends on its own (budget/cancel) after the loop is gone
        assert slot.released.wait(5)
        time.sleep(0.05)
        assert list(tmp_path.iterdir()) == [] and thread_errors == []
        del task
    finally:
        threading.excepthook = old_hook


# -- real polyagent Discussion: start failure, close failure, late member ------------------------


class CleanupFactory(ScriptedFactory):
    def __init__(self, *a, fail_start=(), fail_close=False, **k):
        super().__init__(*a, **k)
        self.fail_start, self.fail_close = set(fail_start), fail_close
        self.cleaned: list = []

    def start(self, spec, cwd, name=None, **kw):
        if any(name.startswith(n) for n in self.fail_start):
            raise RuntimeError(f"{name} failed to start")
        agent = super().start(spec, cwd, name, **kw)
        if self.fail_close:
            def close():
                raise RuntimeError("close failed")
            agent.close = close
        return agent

    def cleanup(self, *, older_than=None, discussion_id=None):
        self.cleaned.append(discussion_id)
        return []


def _finish_script(brief):
    return [
        _action({"action": "brief", "brief": {"goal": "趋势小结", "constraints": [], "assumptions": [],
                                              "acceptance_criteria": []}}),
        _action({"action": "finish", "reason": "够了"}),
        _action({"action": "summary", "summary": good_summary(brief)}),
    ]


async def test_real_start_failure_is_start_failed_and_cleaned_up(brief, tmp_path):
    pytest.importorskip("polyagent")
    factory = CleanupFactory(_finish_script(brief), [], fail_start=("trend",))
    preset = AgentPreset.from_mapping(preset_data(roles=[{"name": "trend", "agent": COPILOT}]))
    slot = ThreadSlot()
    s = AgentSummarizer.from_preset(factory, preset, LIMITS, {}, semaphore=slot, tmp_root=str(tmp_path))
    out = await s.summarize(brief)
    assert (out.source, out.fallback_reason) == ("rules_fallback", "start_failed")
    assert await asyncio.to_thread(slot.released.wait, 5)
    assert len(factory.cleaned) == 1 and isinstance(factory.cleaned[0], str)  # the partial start is reaped


async def test_real_close_failure_still_reaps_by_discussion_id(brief, tmp_path):
    pytest.importorskip("polyagent")
    factory = CleanupFactory(_finish_script(brief), [], fail_close=True)
    preset = AgentPreset.from_mapping(preset_data(roles=[{"name": "trend", "agent": COPILOT}]))
    slot = ThreadSlot()
    s = AgentSummarizer.from_preset(factory, preset, LIMITS, {}, semaphore=slot, tmp_root=str(tmp_path))
    assert (await s.summarize(brief)).source == "agent"
    assert await asyncio.to_thread(slot.released.wait, 5)
    assert len(factory.cleaned) == 1 and list(tmp_path.iterdir()) == []


async def test_real_member_arriving_after_cancel_is_reaped(brief, tmp_path):
    """A member whose start returns only after the caller cancelled is still covered by the
    discussion-id cleanup, which runs after the worker ends and before the slot is freed."""
    pytest.importorskip("polyagent")
    gate = threading.Event()

    class Slow(CleanupFactory):
        def start(self, spec, cwd, name=None, **kw):
            if name.startswith("trend"):
                gate.wait(5)
            return super().start(spec, cwd, name, **kw)

    factory = Slow(_finish_script(brief), [])
    preset = AgentPreset.from_mapping(preset_data(roles=[{"name": "trend", "agent": COPILOT}]))
    slot = ThreadSlot()
    s = AgentSummarizer.from_preset(factory, preset, LIMITS, {}, semaphore=slot, tmp_root=str(tmp_path))
    task = asyncio.create_task(s.summarize(brief))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not slot.released.is_set()  # the worker still owns it
    gate.set()
    assert await asyncio.to_thread(slot.released.wait, 10)
    assert len(factory.cleaned) == 1


# ---- cleanup pool and factory thread ---------------------------------------------------------


async def test_cleanups_share_a_bounded_pool_and_drop_when_full(brief, caplog):
    """Hanging cleanups never add threads: two run, two wait, the rest are dropped with their id;
    every discussion still frees its slot, and released cleanups finish."""
    gate = threading.Event()
    seen: list[str] = []

    def cleanup(discussion_id):
        seen.append(discussion_id)
        gate.wait(10)

    pool = P.CleanupPool(workers=2, backlog=2, name="test-bounded-cleanup")
    discussions = []
    for i in range(6):
        d = FakeDiscussion(record(summary=good_summary(brief)))
        d.id = f"d{i}"
        discussions.append(d)
    slot = ThreadSlot(value=6)
    s, _ = summarizer(*discussions, semaphore=slot, cleanup=cleanup, cleanup_timeout_s=0.05, cleanup_pool=pool)
    try:
        with caplog.at_level("WARNING"):
            for _ in range(6):
                assert (await s.summarize(brief)).source == "agent"
            assert await _until(lambda: slot.events.count("release") == 6)
            cleaners = [t for t in threading.enumerate() if t.name.startswith("test-bounded-cleanup")]
            assert len(cleaners) <= 2
        dropped = [r.getMessage() for r in caplog.records if "cleanup_dropped" in r.getMessage()]
        assert len(dropped) == 2 and "d4" in dropped[0] and "d5" in dropped[1]
        gate.set()
        assert await _until(lambda: sorted(seen) == ["d0", "d1", "d2", "d3"] and pool._pending == 0)
        assert len([t for t in threading.enumerate() if t.name.startswith("test-bounded-cleanup")]) <= 2
    finally:
        gate.set()
        pool.shutdown()


def test_a_factory_thread_that_cannot_start_is_retried(monkeypatch):
    from app.services import trend_agent as TP

    monkeypatch.setattr(TP, "_factory", None)
    monkeypatch.setattr(TP, "_factory_pending", None)
    real_start = threading.Thread.start
    fails = {"n": 1}

    def start(self):
        if self.name == "trend-agent-factory" and fails["n"]:
            fails["n"] -= 1
            raise RuntimeError("can't start new thread")
        return real_start(self)

    made = object()
    monkeypatch.setattr(threading.Thread, "start", start)
    monkeypatch.setattr(TP, "polyagent_module", lambda: SimpleNamespace(PolyAgent=lambda session: made))
    first = TP._factory_future()
    with pytest.raises(RuntimeError, match="can't start"):
        first.result(1)
    assert TP._factory_pending is None
    second = TP._factory_future()
    assert second is not first and second.result(5) is made


# ---- old env names --------------------------------------------------------------------


def test_old_env_presets_stay_restricted_unless_they_say_otherwise(monkeypatch, caplog):
    """Upgrading must not open a single-member preset configured under the old names (it was
    admin-only then); the new name keeps the new default."""
    from app.services import trend_agent

    solo = preset_data(roles=[{"name": "trend", "agent": COPILOT}])
    monkeypatch.setenv("TREND_PANEL_PRESETS", json.dumps([solo, preset_data(id="open", restricted=False,
                                                                            roles=solo["roles"])]))
    monkeypatch.setenv("TREND_PANEL_LIMITS", '{"enabled": true}')
    settings = _settings()
    presets = trend_agent.parse_agent_config(settings).presets
    assert (presets["deep"].restricted, presets["open"].restricted) == (True, False)
    monkeypatch.setattr(trend_agent, "get_settings", lambda: settings)
    with caplog.at_level("WARNING"):
        trend_agent.validate_agent_config()
    assert "旧配置保持受限" in caplog.text and "restricted=false" in caplog.text
    monkeypatch.delenv("TREND_PANEL_PRESETS")
    monkeypatch.setenv("TREND_AGENT_PRESETS", json.dumps([solo]))
    assert trend_agent.parse_agent_config(_settings()).presets["deep"].restricted is False


async def test_a_slot_not_free_within_its_deadline_is_a_rules_fallback(brief):
    held = P.LoopSlot(1)
    await held.acquire()  # another discussion holds the scheduler's slot
    s, calls = summarizer(FakeDiscussion(record(summary=good_summary(brief))),
                          semaphore=P.DeadlineSlot(held, 0.05))
    out = await s.summarize(brief)
    assert (out.source, out.fallback_reason) == ("rules_fallback", "slot_timeout") and calls == []
    held.release()
    await asyncio.sleep(0)
    s, calls = summarizer(FakeDiscussion(record(summary=good_summary(brief))),
                          semaphore=P.DeadlineSlot(held, 0.05))
    assert (await s.summarize(brief)).source == "agent" and len(calls) == 1
