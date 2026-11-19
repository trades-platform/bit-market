"""Scheduled-job API: a ``trend_insight_brief`` job that runs a trend panel needs the same right as
the REST panel request (write scope + ``trend_panel_admins``) at every entry that could start one --
create, update, enable/disable, run now, delete, and a parent whose ``after_job`` child runs a panel.
Viewing stays open; other jobs are unaffected."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.core.config import get_settings
from app.core.database import async_session, init_db
from app.main import app
from app.models.scheduled_job import ScheduledJob
from app.services import trend_panel
from app.services.scheduler.jobs import bootstrap_jobs
from app.services.trend_insight import panel as panel_core
from tests.strategy_helpers import ensure_user

client = TestClient(app)
ADMIN = ("paneladmin", "paneladminpw123")
WRITER = ("panelwriter", "panelwriterpw123")
PRESET = {"id": "deep", "label": "深度", "coordinator": {"kind": "copilot"},
          "roles": [{"name": "trend", "agent": {"kind": "copilot"}}]}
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
    config = trend_panel.PanelConfig(panel_core.PanelLimits(enabled=True),
                                     {"deep": panel_core.PanelPreset.from_mapping(PRESET)})
    monkeypatch.setattr(trend_panel, "panel_config", lambda: config)
    monkeypatch.setattr(get_settings(), "trend_panel_admins", [ADMIN[0]])
    # run-now only stamps the row; the scheduler process is never reached here.


def _auth(user) -> dict:
    resp = client.post("/api/v1/auth/login", data={"username": user[0], "password": user[1]})
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _body(summarizer="panel", **over) -> dict:
    params = {"summarizer": summarizer} | ({"panel_id": "deep"} if summarizer == "panel" else {})
    return {"name": "趋势", "job_name": "trend_insight_brief", "code": "510300", "frequency": "1d",
            "trigger_kind": "fixed_time", "trigger_params": {"time": "15:05"}, "params": params,
            "channels": [], "enabled": False} | over


def _create(user, **kw) -> dict:
    resp = client.post(URL, headers=_auth(user), json=_body(**kw))
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def test_a_plain_writer_cannot_create_a_panel_job():
    resp = client.post(URL, headers=_auth(WRITER), json=_body(params={"summarizer": " Panel ", "panel_id": "deep"}))
    assert resp.status_code == 403 and "trend panel" in resp.json()["detail"]


@pytest.mark.parametrize("call", [
    lambda jid: client.put(f"{URL}/{jid}", headers=_auth(WRITER), json={"name": "改名"}),
    lambda jid: client.post(f"{URL}/{jid}/enable", headers=_auth(WRITER)),
    lambda jid: client.post(f"{URL}/{jid}/disable", headers=_auth(WRITER)),
    lambda jid: client.post(f"{URL}/{jid}/run", headers=_auth(WRITER)),
    lambda jid: client.delete(f"{URL}/{jid}", headers=_auth(WRITER)),
], ids=["update", "enable", "disable", "run", "delete"])
def test_a_plain_writer_cannot_touch_an_existing_panel_job(call):
    job = _create(ADMIN)
    assert call(job["id"]).status_code == 403
    assert client.get(f"{URL}/{job['id']}", headers=_auth(WRITER)).status_code == 200  # viewing is open


def test_a_plain_writer_cannot_switch_a_job_to_the_panel():
    job = _create(WRITER, summarizer="rules")
    resp = client.put(f"{URL}/{job['id']}", headers=_auth(WRITER),
                      json={"params": {"summarizer": "panel", "panel_id": "deep"}})
    assert resp.status_code == 403


def test_a_parent_of_a_panel_child_is_guarded():
    """Running (or enabling) a parent starts its after_job children: a panel child guards the parent."""
    parent = _create(WRITER, summarizer="rules", enabled=True)
    child = _create(ADMIN, enabled=True, trigger_kind="after_job", trigger_params={"parent_id": parent["id"]})
    assert child["enabled"]
    assert client.post(f"{URL}/{parent['id']}/run", headers=_auth(WRITER)).status_code == 403
    assert client.post(f"{URL}/{parent['id']}/run", headers=_auth(ADMIN)).status_code == 200


def test_a_panel_admin_may_do_everything():
    job = _create(ADMIN)
    headers = _auth(ADMIN)
    assert client.put(f"{URL}/{job['id']}", headers=headers, json={"name": "改名"}).status_code == 200
    assert client.post(f"{URL}/{job['id']}/enable", headers=headers).status_code == 200
    assert client.post(f"{URL}/{job['id']}/run", headers=headers).status_code == 200
    assert client.post(f"{URL}/{job['id']}/disable", headers=headers).status_code == 200
    assert client.delete(f"{URL}/{job['id']}", headers=headers).status_code == 204


def test_non_panel_jobs_are_unaffected():
    job = _create(WRITER, summarizer="llm")
    headers = _auth(WRITER)
    assert client.put(f"{URL}/{job['id']}", headers=headers, json={"name": "改名"}).status_code == 200
    assert client.post(f"{URL}/{job['id']}/enable", headers=headers).status_code == 200
    assert client.post(f"{URL}/{job['id']}/run", headers=headers).status_code == 200
    assert client.delete(f"{URL}/{job['id']}", headers=headers).status_code == 204


# ---- stale manual runs (a queued /run never turns into a panel run) --------------------------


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
async def test_a_queued_run_is_dropped_when_the_chain_becomes_a_panel(switch):
    parent = _create(WRITER, summarizer="rules", enabled=True)
    child = _create(WRITER, summarizer="rules", enabled=True, trigger_kind="after_job",
                    trigger_params={"parent_id": parent["id"]})
    assert client.post(f"{URL}/{parent['id']}/run", headers=_auth(WRITER)).status_code == 200
    assert await _stamp(parent["id"]) is not None

    target = child if switch == "child" else parent
    resp = client.put(f"{URL}/{target['id']}", headers=_auth(ADMIN),
                      json={"params": {"summarizer": "panel", "panel_id": "deep"}})
    assert resp.status_code == 200, resp.text
    assert await _stamp(parent["id"]) is None

    scheduler, manager, chained = _scheduler()
    assert not await _fire(scheduler, manager, parent["id"])
    assert chained == []

    # The admin asking again is a fresh, authorised request: it runs (and starts the panel child).
    assert client.post(f"{URL}/{parent['id']}/run", headers=_auth(ADMIN)).status_code == 200
    assert await _fire(scheduler, manager, parent["id"])
    assert chained == [child["id"]]


async def test_enabling_a_panel_child_drops_the_parents_queued_run():
    parent = _create(WRITER, summarizer="rules", enabled=True)
    child = _create(ADMIN, enabled=False, trigger_kind="after_job", trigger_params={"parent_id": parent["id"]})
    assert client.post(f"{URL}/{parent['id']}/run", headers=_auth(WRITER)).status_code == 200  # child is off
    assert client.post(f"{URL}/{child['id']}/enable", headers=_auth(ADMIN)).status_code == 200
    assert await _stamp(parent["id"]) is None
    scheduler, manager, chained = _scheduler()
    assert not await _fire(scheduler, manager, parent["id"]) and chained == []


async def test_non_panel_writes_keep_a_queued_run():
    job = _create(WRITER, summarizer="rules", enabled=True)
    assert client.post(f"{URL}/{job['id']}/run", headers=_auth(WRITER)).status_code == 200
    assert client.put(f"{URL}/{job['id']}", headers=_auth(WRITER), json={"name": "改名"}).status_code == 200
    assert await _stamp(job["id"]) is not None


# ---- meta -----------------------------------------------------------------------------------


def test_meta_hides_the_panel_choices_from_callers_without_panel_access(monkeypatch):
    import dataclasses

    from app.api import scheduled_job as api
    from app.services.scheduler.registry import ParamOption

    real = api._pickable_jobs

    def with_preset():
        out = []
        for spec in real():
            if spec.name == "trend_insight_brief":
                params = tuple(dataclasses.replace(f, options=(ParamOption(value="deep", label="深度"),))
                               if f.name == "panel_id" else f for f in spec.params)
                spec = dataclasses.replace(spec, params=params)
            out.append(spec)
        return out

    monkeypatch.setattr(api, "_pickable_jobs", with_preset)

    def fields(user):
        meta = client.get(f"{URL}/meta", headers=_auth(user)).json()
        spec = next(j for j in meta["job_names"] if j["name"] == "trend_insight_brief")
        return {f["name"]: [o["value"] for o in f["options"]] for f in spec["params"]}

    admin, writer = fields(ADMIN), fields(WRITER)
    assert "panel" in admin["summarizer"] and admin["panel_id"] == ["deep"]
    assert "panel" not in writer["summarizer"] and {"rules", "llm"} <= set(writer["summarizer"])
    assert writer["panel_id"] == []
    job = _create(ADMIN)  # an existing panel job still reads back as stored
    assert client.get(f"{URL}/{job['id']}", headers=_auth(WRITER)).json()["params"]["summarizer"] == "panel"
