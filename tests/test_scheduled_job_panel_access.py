"""Scheduled-job API: a ``trend_insight_brief`` job that runs a **restricted** trend agent preset
needs the same right as the REST request for it (write scope + ``trend_agent_admins``) at every
entry that could start one --
create, update, enable/disable, run now, delete, and a parent whose ``after_job`` child runs an agent.
Viewing stays open; other jobs are unaffected."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.core.config import get_settings
from app.core.database import async_session, init_db
from app.main import app
from app.models.scheduled_job import ScheduledJob
from app.services import trend_agent
from app.services.scheduler.jobs import bootstrap_jobs
from app.services.trend_insight import agent as agent_core
from tests.strategy_helpers import ensure_user

client = TestClient(app)
ADMIN = ("agentadmin", "agentadminpw123")
WRITER = ("agentwriter", "agentwriterpw123")
PRESET = {"id": "deep", "label": "深度", "coordinator": {"kind": "copilot"},
          "roles": [{"name": "trend", "agent": {"kind": "copilot"}},
                    {"name": "risk", "agent": {"kind": "copilot"}}]}  # 2 members: restricted
SOLO = {"id": "default", "label": "默认 agent", "agent": {"kind": "copilot"}}  # unrestricted
URL = "/api/v1/scheduled-jobs"


@pytest.fixture(autouse=True)
async def _setup(monkeypatch):
    bootstrap_jobs()
    await init_db()
    async with async_session() as db:
        await db.execute(delete(ScheduledJob))
        await db.commit()
    await ensure_user(*ADMIN)
    await ensure_user(*WRITER)
    config = trend_agent.AgentConfig(agent_core.AgentLimits(enabled=True),
                                     {"deep": agent_core.AgentPreset.from_mapping(PRESET),
                                      "default": agent_core.AgentPreset.from_mapping(SOLO)})
    monkeypatch.setattr(trend_agent, "agent_config", lambda: config)
    monkeypatch.setattr(get_settings(), "trend_agent_admins", [ADMIN[0]])
    # run-now only stamps the row; the scheduler process is never reached here.


def _auth(user) -> dict:
    resp = client.post("/api/v1/auth/login", data={"username": user[0], "password": user[1]})
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _body(summarizer="agent", **over) -> dict:
    params = {"summarizer": summarizer} | ({"agent_id": "deep"} if summarizer == "agent" else {})
    return {"name": "趋势", "job_name": "trend_insight_brief", "code": "510300", "frequency": "1d",
            "trigger_kind": "fixed_time", "trigger_params": {"time": "15:05"}, "params": params,
            "channels": [], "enabled": False} | over


def _create(user, **kw) -> dict:
    resp = client.post(URL, headers=_auth(user), json=_body(**kw))
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


#: What a plain writer hears for a preset they may not pick: only the presets they may use.
NOT_YOURS = "`agent_id` must be one of default"


@pytest.mark.parametrize("agent_id", ["deep", "nope"])
def test_a_plain_writer_cannot_create_a_agent_job(agent_id):
    """A restricted id answers exactly like an unknown one, and no restricted id is listed."""
    resp = client.post(URL, headers=_auth(WRITER), json=_body(params={"summarizer": " Agent ", "agent_id": agent_id}))
    assert resp.status_code == 422 and resp.json()["detail"].startswith(NOT_YOURS)
    assert "deep" not in resp.json()["detail"].replace(f"'{agent_id}'", "")


@pytest.mark.parametrize("call", [
    lambda jid: client.put(f"{URL}/{jid}", headers=_auth(WRITER), json={"name": "改名"}),
    lambda jid: client.post(f"{URL}/{jid}/enable", headers=_auth(WRITER)),
    lambda jid: client.post(f"{URL}/{jid}/disable", headers=_auth(WRITER)),
    lambda jid: client.post(f"{URL}/{jid}/run", headers=_auth(WRITER)),
    lambda jid: client.delete(f"{URL}/{jid}", headers=_auth(WRITER)),
], ids=["update", "enable", "disable", "run", "delete"])
def test_a_plain_writer_cannot_touch_an_existing_agent_job(call):
    job = _create(ADMIN)
    assert call(job["id"]).status_code == 403
    assert client.get(f"{URL}/{job['id']}", headers=_auth(WRITER)).status_code == 200  # viewing is open


def test_a_plain_writer_cannot_switch_a_job_to_the_agent():
    job = _create(WRITER, summarizer="rules")
    resp = client.put(f"{URL}/{job['id']}", headers=_auth(WRITER),
                      json={"params": {"summarizer": "agent", "agent_id": "deep"}})
    assert resp.status_code == 422 and resp.json()["detail"].startswith(NOT_YOURS)


def test_a_parent_of_a_agent_child_is_guarded():
    """Running (or enabling) a parent starts its after_job children: an agent child guards the parent."""
    parent = _create(WRITER, summarizer="rules", enabled=True)
    child = _create(ADMIN, enabled=True, trigger_kind="after_job", trigger_params={"parent_id": parent["id"]})
    assert child["enabled"]
    assert client.post(f"{URL}/{parent['id']}/run", headers=_auth(WRITER)).status_code == 403
    assert client.post(f"{URL}/{parent['id']}/run", headers=_auth(ADMIN)).status_code == 200


def test_a_agent_admin_may_do_everything():
    job = _create(ADMIN)
    headers = _auth(ADMIN)
    assert client.put(f"{URL}/{job['id']}", headers=headers, json={"name": "改名"}).status_code == 200
    assert client.post(f"{URL}/{job['id']}/enable", headers=headers).status_code == 200
    assert client.post(f"{URL}/{job['id']}/run", headers=headers).status_code == 200
    assert client.post(f"{URL}/{job['id']}/disable", headers=headers).status_code == 200
    assert client.delete(f"{URL}/{job['id']}", headers=headers).status_code == 204


def test_non_agent_jobs_are_unaffected():
    job = _create(WRITER, summarizer="llm")
    headers = _auth(WRITER)
    assert client.put(f"{URL}/{job['id']}", headers=headers, json={"name": "改名"}).status_code == 200
    assert client.post(f"{URL}/{job['id']}/enable", headers=headers).status_code == 200
    assert client.post(f"{URL}/{job['id']}/run", headers=headers).status_code == 200
    assert client.delete(f"{URL}/{job['id']}", headers=headers).status_code == 204


# ---- stale manual runs (a queued /run never turns into an agent run) --------------------------


async def _stamp(job_id: int):
    async with async_session() as db:
        return (await db.get(ScheduledJob, job_id)).run_requested_at


def _scheduler():
    from zoneinfo import ZoneInfo

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from app.scheduler.manager import SchedulerManager
    from app.services.scheduler.runner import JobRuntime

    class NoKline:
        async def fetch(self, *a, **kw):
            return None

        async def fetch_many(self, *a, **kw):
            return {}

    chained: list[int] = []
    runtime = JobRuntime(kline=NoKline(), settings=get_settings(),
                         start_chained=lambda child, depth: chained.append(child))
    scheduler = AsyncIOScheduler(timezone=ZoneInfo("Asia/Shanghai"))
    return scheduler, SchedulerManager(scheduler, runtime), chained


async def _fire(scheduler, manager, job_id: int) -> bool:
    """Reconcile, then really run any one-shot it queued for ``job_id`` (dispatch is the recorder)."""
    await manager.reconcile()
    shots = [j for j in scheduler.get_jobs() if j.id.startswith(f"run-{job_id}-")]
    for shot in shots:
        await shot.func(*shot.args)
        scheduler.remove_job(shot.id)
    return bool(shots)


@pytest.mark.parametrize("switch", ["child", "root"])
async def test_a_queued_run_is_dropped_when_the_chain_becomes_a_agent(switch):
    parent = _create(WRITER, summarizer="rules", enabled=True)
    child = _create(WRITER, summarizer="rules", enabled=True, trigger_kind="after_job",
                    trigger_params={"parent_id": parent["id"]})
    assert client.post(f"{URL}/{parent['id']}/run", headers=_auth(WRITER)).status_code == 200
    assert await _stamp(parent["id"]) is not None

    target = child if switch == "child" else parent
    resp = client.put(f"{URL}/{target['id']}", headers=_auth(ADMIN),
                      json={"params": {"summarizer": "agent", "agent_id": "deep"}})
    assert resp.status_code == 200, resp.text
    assert await _stamp(parent["id"]) is None

    scheduler, manager, chained = _scheduler()
    assert not await _fire(scheduler, manager, parent["id"])
    assert chained == []

    # The admin asking again is a fresh, authorised request: it runs (and starts the agent child).
    assert client.post(f"{URL}/{parent['id']}/run", headers=_auth(ADMIN)).status_code == 200
    assert await _fire(scheduler, manager, parent["id"])
    assert chained == [child["id"]]


async def test_enabling_a_agent_child_drops_the_parents_queued_run():
    parent = _create(WRITER, summarizer="rules", enabled=True)
    child = _create(ADMIN, enabled=False, trigger_kind="after_job", trigger_params={"parent_id": parent["id"]})
    assert client.post(f"{URL}/{parent['id']}/run", headers=_auth(WRITER)).status_code == 200  # child is off
    assert client.post(f"{URL}/{child['id']}/enable", headers=_auth(ADMIN)).status_code == 200
    assert await _stamp(parent["id"]) is None
    scheduler, manager, chained = _scheduler()
    assert not await _fire(scheduler, manager, parent["id"]) and chained == []


async def test_non_agent_writes_keep_a_queued_run():
    job = _create(WRITER, summarizer="rules", enabled=True)
    assert client.post(f"{URL}/{job['id']}/run", headers=_auth(WRITER)).status_code == 200
    assert client.put(f"{URL}/{job['id']}", headers=_auth(WRITER), json={"name": "改名"}).status_code == 200
    assert await _stamp(job["id"]) is not None


# ---- meta -----------------------------------------------------------------------------------


def test_meta_hides_the_agent_choices_from_callers_without_agent_access(monkeypatch):
    import dataclasses

    from app.api import scheduled_job as api
    from app.services.scheduler.registry import ParamOption

    real = api._pickable_jobs

    def with_preset():
        out = []
        for spec in real():
            if spec.name == "trend_insight_brief":
                params = tuple(dataclasses.replace(f, options=(ParamOption(value="deep", label="深度"),
                                                               ParamOption(value="default", label="默认")))
                               if f.name == "agent_id" else f for f in spec.params)
                spec = dataclasses.replace(spec, params=params)
            out.append(spec)
        return out

    monkeypatch.setattr(api, "_pickable_jobs", with_preset)

    def fields(user):
        meta = client.get(f"{URL}/meta", headers=_auth(user)).json()
        spec = next(j for j in meta["job_names"] if j["name"] == "trend_insight_brief")
        return {f["name"]: [o["value"] for o in f["options"]] for f in spec["params"]}

    admin, writer = fields(ADMIN), fields(WRITER)
    assert "agent" in admin["summarizer"] and admin["agent_id"] == ["deep", "default"]
    # A plain writer keeps the agent summarizer (the default) and the unrestricted preset only.
    assert {"agent", "rules", "llm"} <= set(writer["summarizer"])
    assert writer["agent_id"] == ["default"]
    job = _create(ADMIN)  # an existing agent job still reads back as stored
    assert client.get(f"{URL}/{job['id']}", headers=_auth(WRITER)).json()["params"]["summarizer"] == "agent"


@pytest.mark.parametrize("params", [
    {"summarizer": "agent", "agent_id": "default"},
    {"summarizer": "agent"},  # the default preset
    {},  # the job's default summarizer is agent
    {"summarizer": "panel", "panel_id": "default"},  # the deprecated names
])
def test_a_plain_writer_may_run_an_unrestricted_agent_job(params):
    job = _create(WRITER, params=params)
    assert "panel_id" not in job["params"] and job["params"].get("summarizer") in (None, "agent")
    assert client.post(f"{URL}/{job['id']}/enable", headers=_auth(WRITER)).status_code == 200
    assert client.post(f"{URL}/{job['id']}/run", headers=_auth(WRITER)).status_code in (200, 202)


def test_the_deprecated_panel_names_still_guard_a_restricted_preset():
    resp = client.post(URL, headers=_auth(WRITER), json=_body(params={"summarizer": "panel", "panel_id": "deep"}))
    assert resp.status_code == 422 and resp.json()["detail"].startswith(NOT_YOURS)
    resp = client.post(URL, headers=_auth(ADMIN), json=_body(params={"summarizer": "panel", "panel_id": "deep"}))
    assert resp.status_code == 201 and resp.json()["params"] == {"summarizer": "agent", "agent_id": "deep"}


# ---- FIXEDAG regressions --------------------------------------------------------------------


async def _store_params(job_id: int, params: dict) -> None:
    """Write params straight to the row, as an old (pre-rename) deployment left them."""
    async with async_session() as db:
        row = await db.get(ScheduledJob, job_id)
        row.params = params
        await db.commit()


async def test_an_update_without_params_renames_old_panel_params():
    job = _create(ADMIN)
    await _store_params(job["id"], {"summarizer": "panel", "panel_id": "deep"})
    resp = client.put(f"{URL}/{job['id']}", headers=_auth(ADMIN), json={"name": "改名"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["params"] == {"summarizer": "agent", "agent_id": "deep"}


@pytest.mark.parametrize("summarizer", ["rules", "llm"])
async def test_switching_an_old_panel_job_to_rules_or_llm_drops_its_hidden_preset(summarizer):
    """The web form sends the stored params back with only the summarizer changed: the stale
    panel_id of a preset that no longer exists must not make the save a 422."""
    job = _create(ADMIN)
    await _store_params(job["id"], {"summarizer": "panel", "panel_id": "gone"})
    resp = client.put(f"{URL}/{job['id']}", headers=_auth(ADMIN),
                      json={"params": {"summarizer": summarizer, "panel_id": "gone"}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["params"] == {"summarizer": summarizer}


async def test_repeated_run_requests_never_stack_one_shots(monkeypatch):
    job = _create(WRITER, summarizer="rules", enabled=True)
    scheduler, manager, _ = _scheduler()
    for _ in range(3):
        assert client.post(f"{URL}/{job['id']}/run", headers=_auth(WRITER)).status_code == 200
        await manager.reconcile()
    shots = [j for j in scheduler.get_jobs() if j.id.startswith(f"run-{job['id']}-")]
    assert len(shots) == 1
    # Still queued or running: folded in. Once it has run, a new request fires again.
    await shots[0].func(*shots[0].args)
    scheduler.remove_job(shots[0].id)
    assert client.post(f"{URL}/{job['id']}/run", headers=_auth(WRITER)).status_code == 200
    assert await _fire(scheduler, manager, job["id"])


def _reload_config(monkeypatch, **presets):
    """A restart with another agent configuration: loaded after every stamp so far."""
    from datetime import UTC, datetime, timedelta

    config = trend_agent.AgentConfig(agent_core.AgentLimits(enabled=True),
                                     {k: agent_core.AgentPreset.from_mapping(v) for k, v in presets.items()})
    monkeypatch.setattr(trend_agent, "agent_config", lambda: config)
    later = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=1)
    monkeypatch.setattr(trend_agent, "config_loaded_at", lambda: later)


@pytest.mark.parametrize("where", ["self", "after_job child"])
async def test_a_run_queued_before_a_preset_became_restricted_is_dropped(monkeypatch, where):
    """A writer queued a run of an (unrestricted) agent job / chain; the operator then made that
    preset restricted and restarted: the scheduler drops the request instead of dispatching it."""
    root = _create(WRITER, enabled=True,
                   params={"summarizer": "rules" if where != "self" else "agent"} | (
                       {"agent_id": "default"} if where == "self" else {}))
    child = None
    if where != "self":
        child = _create(WRITER, enabled=True, trigger_kind="after_job", trigger_params={"parent_id": root["id"]},
                        params={"summarizer": "agent", "agent_id": "default"})
    assert client.post(f"{URL}/{root['id']}/run", headers=_auth(WRITER)).status_code == 200
    _reload_config(monkeypatch, deep=PRESET, default=SOLO | {"restricted": True})
    scheduler, manager, chained = _scheduler()
    assert not await _fire(scheduler, manager, root["id"])
    assert await _stamp(root["id"]) is None and chained == []
    assert child is None or child["id"] not in chained


async def test_a_run_queued_after_the_configuration_loaded_still_fires(monkeypatch):
    job = _create(ADMIN, enabled=True)  # restricted "deep", requested by an agent admin
    from datetime import UTC, datetime, timedelta

    earlier = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=5)
    monkeypatch.setattr(trend_agent, "config_loaded_at", lambda: earlier)
    assert client.post(f"{URL}/{job['id']}/run", headers=_auth(ADMIN)).status_code == 200
    scheduler, manager, _ = _scheduler()
    assert await _fire(scheduler, manager, job["id"])
