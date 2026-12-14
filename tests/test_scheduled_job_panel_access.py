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


def test_a_plain_writer_cannot_touch_an_existing_agent_job():
    jid = _create(ADMIN)["id"]
    headers = _auth(WRITER)
    for method, path, body in (("PUT", "", {"name": "改名"}), ("POST", "/enable", None), ("POST", "/disable", None),
                               ("POST", "/run", None), ("DELETE", "", None)):
        resp = client.request(method, f"{URL}/{jid}{path}", headers=headers, json=body)
        assert resp.status_code == 403, (method, path)
    assert client.get(f"{URL}/{jid}", headers=headers).status_code == 200  # viewing is open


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


async def _incarnation(job_id: int) -> str | None:
    async with async_session() as db:
        return (await db.get(ScheduledJob, job_id)).incarnation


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

    class Chained(list):
        """The started children (compares as the id list); ``origins`` keeps what each inherited."""

        origins: list

    chained = Chained()
    chained.origins = []
    chained.origins = []

    def start(child, depth, *origin):
        chained.append(child)
        chained.origins.append(origin[0] if origin else None)

    runtime = JobRuntime(kline=NoKline(), settings=get_settings(), start_chained=start)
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
    {},  # the job's default summarizer is agent, on the default preset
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


async def test_switching_an_old_panel_job_to_rules_drops_its_hidden_preset():
    """The web form sends the stored params back with only the summarizer changed: the stale
    panel_id of a preset that no longer exists must not make the save a 422."""
    job = _create(ADMIN)
    await _store_params(job["id"], {"summarizer": "panel", "panel_id": "gone"})
    resp = client.put(f"{URL}/{job['id']}", headers=_auth(ADMIN),
                      json={"params": {"summarizer": "rules", "panel_id": "gone"}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["params"] == {"summarizer": "rules"}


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
    """Another agent configuration (a restart, or a web preset edit seen by the scheduler)."""
    config = trend_agent.AgentConfig(agent_core.AgentLimits(enabled=True),
                                     {k: agent_core.AgentPreset.from_mapping(v) for k, v in presets.items()})
    monkeypatch.setattr(trend_agent, "agent_config", lambda: config)


async def _runs(job_id: int) -> list:
    from sqlalchemy import select

    from app.models.scheduled_job import JobRun

    async with async_session() as db:
        return list((await db.execute(select(JobRun).where(JobRun.job_id == job_id))).scalars().all())


async def _requested_by(job_id: int):
    async with async_session() as db:
        return (await db.get(ScheduledJob, job_id)).run_requested_by


async def _user_id(name: str) -> int:
    from app.crud.user import get_user_by_username

    async with async_session() as db:
        return (await get_user_by_username(db, name)).id


async def _refused(job_id: int) -> bool:
    from app.services.scheduler.runner import MANUAL_REFUSED

    return [(r.status, r.error) for r in await _runs(job_id)] == [("skipped", MANUAL_REFUSED)]


@pytest.mark.parametrize("where", ["self", "after_job child"])
async def test_a_run_queued_before_a_preset_became_restricted_is_refused_where_it_is_used(monkeypatch, where):
    """A writer queued a run of an (unrestricted) agent job / chain; the preset was then made
    restricted. The claim does not judge the requester -- the job does, against the very preset
    it is about to discuss with: refused (``skipped``), no fan-out; a child inherits the origin."""
    from app.services.scheduler import runner

    root = _create(WRITER, enabled=True,
                   params={"summarizer": "rules" if where != "self" else "agent"} | (
                       {"agent_id": "default"} if where == "self" else {}))
    child = None
    if where != "self":
        child = _create(WRITER, enabled=True, trigger_kind="after_job", trigger_params={"parent_id": root["id"]},
                        params={"summarizer": "agent", "agent_id": "default"})
    assert client.post(f"{URL}/{root['id']}/run", headers=_auth(WRITER)).status_code == 200
    assert await _requested_by(root["id"]) == WRITER[0]
    _reload_config(monkeypatch, deep=PRESET, default=SOLO | {"restricted": True})
    scheduler, manager, chained = _scheduler()
    assert await _fire(scheduler, manager, root["id"])
    assert await _stamp(root["id"]) is None and await _requested_by(root["id"]) is None
    if child is None:
        assert await _refused(root["id"]) and chained == []
        return
    assert [r.status for r in await _runs(root["id"])] == ["ok"] and chained == [child["id"]]
    origin = chained.origins[0]
    assert origin == runner.ManualOrigin(
        await _user_id(WRITER[0]), WRITER[0], incarnation=await _incarnation(child["id"])
    )
    runtime = runner.JobRuntime(kline=None, settings=get_settings(), start_chained=lambda *a: None)
    await runner.run_job(child["id"], runtime, depth=1, origin=origin)
    assert await _refused(child["id"])


async def test_an_admins_queued_run_survives_an_unrelated_configuration_change(monkeypatch):
    """No more "requested before the configuration loaded" guess: an agent admin's request of a
    restricted job still fires after any preset edit (here: another preset relabelled)."""
    job = _create(ADMIN, enabled=True)  # restricted "deep", requested by an agent admin
    assert client.post(f"{URL}/{job['id']}/run", headers=_auth(ADMIN)).status_code == 200
    _reload_config(monkeypatch, deep=PRESET, default=SOLO | {"label": "改名"})
    scheduler, manager, _ = _scheduler()
    assert await _fire(scheduler, manager, job["id"])
    runs = await _runs(job["id"])
    assert len(runs) == 1 and runs[0].error != "manual run refused: the requester may not run this " \
        "job's restricted agent preset"


async def test_a_writers_unrestricted_run_survives_an_unrelated_preset_change(monkeypatch):
    job = _create(WRITER, enabled=True, params={"summarizer": "agent", "agent_id": "default"})
    assert client.post(f"{URL}/{job['id']}/run", headers=_auth(WRITER)).status_code == 200
    _reload_config(monkeypatch, deep=PRESET | {"label": "改名", "restricted": True}, default=SOLO)
    scheduler, manager, _ = _scheduler()
    assert await _fire(scheduler, manager, job["id"])


async def test_a_requester_removed_from_the_agent_admins_is_refused(monkeypatch):
    job = _create(ADMIN, enabled=True)
    assert client.post(f"{URL}/{job['id']}/run", headers=_auth(ADMIN)).status_code == 200
    monkeypatch.setattr(get_settings(), "trend_agent_admins", [])
    scheduler, manager, _ = _scheduler()
    assert await _fire(scheduler, manager, job["id"])
    assert await _stamp(job["id"]) is None and await _refused(job["id"])


@pytest.mark.parametrize("change", ["same-name new account", "deactivated", "legacy stamp without id"])
async def test_the_requester_is_the_stored_user_id_not_the_name(change):
    """The origin is checked by user id: a new account that reuses a deleted admin's name does not
    inherit the request, a deactivated admin is refused, and a stamp without an id (from before the
    column) never authorises a restricted preset."""
    from sqlalchemy import update

    from app.models.user import User

    job = _create(ADMIN, enabled=True)
    assert client.post(f"{URL}/{job['id']}/run", headers=_auth(ADMIN)).status_code == 200
    async with async_session() as db:
        if change == "same-name new account":
            await db.execute(update(User).where(User.username == ADMIN[0]).values(username="agentadmin-old"))
        elif change == "deactivated":
            await db.execute(update(User).where(User.username == ADMIN[0]).values(is_active=False))
        else:
            await db.execute(update(ScheduledJob).where(ScheduledJob.id == job["id"])
                             .values(run_requested_by_id=None))
        await db.commit()
    if change == "same-name new account":
        await ensure_user(*ADMIN)  # a fresh row with the admin's name
    try:
        scheduler, manager, _ = _scheduler()
        assert await _fire(scheduler, manager, job["id"])
        assert await _refused(job["id"])
    finally:
        async with async_session() as db:  # the users are shared with the other tests
            await db.execute(update(User).where(User.username == ADMIN[0]).values(is_active=True))
            await db.commit()


async def test_unverified_presets_defer_every_claim_naming_a_db_preset(monkeypatch):
    """While the DB presets cannot be read, a chain naming a non-.env id is not claimed -- for an
    agent admin too; the request stays queued and fires once they are readable again."""
    job = _create(ADMIN, enabled=True)
    assert client.post(f"{URL}/{job['id']}/run", headers=_auth(ADMIN)).status_code == 200
    await _store_params(job["id"], {"summarizer": "agent", "agent_id": "webby"})  # a web preset's id
    stamped = await _stamp(job["id"])
    monkeypatch.setattr(trend_agent, "presets_unverified", lambda: True)
    monkeypatch.setattr(trend_agent, "refresh_agent_presets", _noop_refresh)
    scheduler, manager, _ = _scheduler()
    assert not await _fire(scheduler, manager, job["id"])
    assert await _stamp(job["id"]) == stamped
    monkeypatch.setattr(trend_agent, "presets_unverified", lambda: False)
    assert await _fire(scheduler, manager, job["id"])
    # ... and an .env preset's chain is never deferred.
    monkeypatch.setattr(trend_agent, "settings_agent_config", trend_agent.agent_config)
    other = _create(ADMIN, enabled=True, name="配置预设任务")
    assert client.post(f"{URL}/{other['id']}/run", headers=_auth(ADMIN)).status_code == 200
    monkeypatch.setattr(trend_agent, "presets_unverified", lambda: True)
    assert await _fire(scheduler, manager, other["id"])


async def _noop_refresh(*_a, **_kw) -> None:
    return None


async def test_dropping_a_stale_request_never_clears_a_newer_one(monkeypatch):
    """``drop_stale_run_requests`` clears by CAS on the exact (at, by_id) it judged: the admin
    asking again between its read and its clear keeps the newer request queued."""
    from datetime import timedelta

    from sqlalchemy import update

    from app.services.scheduler import agent_chain

    job = _create(WRITER, enabled=True, params={"summarizer": "agent", "agent_id": "default"})
    assert client.post(f"{URL}/{job['id']}/run", headers=_auth(WRITER)).status_code == 200
    writer_at = await _stamp(job["id"])
    admin_id = await _user_id(ADMIN[0])
    _reload_config(monkeypatch, deep=PRESET, default=SOLO | {"restricted": True})
    original = agent_chain.origin_problem

    async def judged_then_requested_again(db, preset, user_id):
        problem = await original(db, preset, user_id)  # the writer: may not
        async with async_session() as other:
            await other.execute(update(ScheduledJob).where(ScheduledJob.id == job["id"]).values(
                run_requested_at=writer_at + timedelta(seconds=1), run_requested_by=ADMIN[0],
                run_requested_by_id=admin_id))
            await other.commit()
        return problem

    monkeypatch.setattr(agent_chain, "origin_problem", judged_then_requested_again)
    async with async_session() as db:
        await agent_chain.drop_stale_run_requests(db, await db.get(ScheduledJob, job["id"]))
    assert await _requested_by(job["id"]) == ADMIN[0]
    assert await _stamp(job["id"]) == writer_at + timedelta(seconds=1)


async def test_a_claimed_run_is_rechecked_before_it_runs_and_starts_no_children(monkeypatch):
    """The window after the claim: the one-shot is queued (recorded, not run), then the child's
    preset is made restricted -- the run itself re-checks the requester, is recorded ``skipped``
    and fans out to nothing."""
    from app.services.scheduler import runner
    from app.services.scheduler.runner import MANUAL_REFUSED

    job = _create(WRITER, enabled=True, params={"summarizer": "agent", "agent_id": "default"})
    child = _create(WRITER, enabled=True, trigger_kind="after_job", trigger_params={"parent_id": job["id"]},
                    params={"summarizer": "rules"})
    assert client.post(f"{URL}/{job['id']}/run", headers=_auth(WRITER)).status_code == 200
    scheduler, manager, chained = _scheduler()
    await manager.reconcile()  # claims and queues the one-shot (the recorder: nothing has run)
    shots = [j for j in scheduler.get_jobs() if j.id.startswith(f"run-{job['id']}-")]
    assert len(shots) == 1 and await _stamp(job["id"]) is None
    assert shots[0].args[1] == runner.ManualOrigin(
        await _user_id(WRITER[0]), WRITER[0], incarnation=await _incarnation(job["id"])
    )
    _reload_config(monkeypatch, deep=PRESET, default=SOLO | {"restricted": True})
    await shots[0].func(*shots[0].args)
    runs = await _runs(job["id"])
    assert [(r.status, r.error) for r in runs] == [("skipped", MANUAL_REFUSED)]
    assert chained == [] and await _runs(child["id"]) == []


async def test_the_chain_of_a_manual_run_carries_its_requester(monkeypatch):
    """Fan-out of a manual run passes the origin on, so a restricted child is re-checked too."""
    from app.services.scheduler import runner

    parent = _create(WRITER, summarizer="rules", enabled=True)
    child = _create(WRITER, enabled=True, trigger_kind="after_job", trigger_params={"parent_id": parent["id"]},
                    params={"summarizer": "agent", "agent_id": "default"})
    origins = []
    runtime = runner.JobRuntime(kline=None, settings=get_settings(),
                                start_chained=lambda cid, depth, *origin: origins.append((cid, origin)))
    writer = runner.ManualOrigin(await _user_id(WRITER[0]), WRITER[0])
    await runner.run_job(parent["id"], runtime, origin=writer)
    expected_child_origin = runner.ManualOrigin(
        writer.user_id, writer.requested_by, incarnation=await _incarnation(child["id"])
    )
    assert origins == [(child["id"], (expected_child_origin,))]
    _reload_config(monkeypatch, deep=PRESET, default=SOLO | {"restricted": True})
    await runner.run_job(child["id"], runtime, depth=1, origin=origins[0][1][0])
    assert await _refused(child["id"])
