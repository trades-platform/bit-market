"""Web-edited trend agent presets (``/api/v1/trend-insight/agents``): admin-only CRUD, the Settings
presets merged read-only (a configured id wins), provider snapshots, one default, job references,
and every process (web, scheduler) reading the current rows."""

from __future__ import annotations

from contextlib import aclosing

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.core.config import get_settings
from app.core.database import async_session, init_db
from app.crud import llm_provider as provider_crud
from app.main import app
from app.models.llm_provider import LlmProvider
from app.models.scheduled_job import ScheduledJob
from app.models.trend_agent_preset import TrendAgentPreset
from app.services import trend_agent
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs import bootstrap_jobs
from app.services.scheduler.jobs.trend_insight import trend_insight_brief
from app.services.trend_insight import agent as agent_core
from tests.strategy_helpers import ensure_user
from tests.test_trend_insight_job import CHANGED, FakeAgent, FakeKline

client = TestClient(app)
ADMIN = ("presetadmin", "presetadminpw123")
WRITER = ("presetwriter", "presetwriterpw123")
URL = "/api/v1/trend-insight/agents"
JOBS = "/api/v1/scheduled-jobs"
SECRET = "sk-very-secret-key"
CONFIG_PRESET = {"id": "cfg", "label": "配置预设", "agent": {"kind": "copilot"}}


@pytest.fixture(autouse=True)
async def _setup(monkeypatch):
    bootstrap_jobs()
    await init_db()
    async with async_session() as db:
        for model in (ScheduledJob, TrendAgentPreset, LlmProvider):
            await db.execute(delete(model))
        await db.commit()
    await ensure_user(*ADMIN)
    await ensure_user(*WRITER)
    base = trend_agent.AgentConfig(agent_core.AgentLimits(enabled=True),
                                   {"cfg": agent_core.AgentPreset.from_mapping(CONFIG_PRESET)})
    monkeypatch.setattr(trend_agent, "settings_agent_config", lambda: base)
    monkeypatch.setattr(trend_agent, "polyagent_module", lambda: object())
    monkeypatch.setattr(get_settings(), "trend_agent_admins", [ADMIN[0]])
    trend_agent.reset_db_presets()
    yield
    async with async_session() as db:
        await db.execute(delete(TrendAgentPreset))
        await db.commit()
    trend_agent.reset_db_presets()


def _auth(user) -> dict:
    resp = client.post("/api/v1/auth/login", data={"username": user[0], "password": user[1]})
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _provider(name="anthropic", *, protocol="anthropic", enabled=True, key=SECRET,
                    model="claude-sonnet") -> int:
    async with async_session() as db:
        row = await provider_crud.create_provider(
            db, name=name, type="anthropic", protocol=protocol, base_url="https://llm.example.com",
            api_key=key, model=model, enabled=enabled)
        return row.id


def _solo(pid: int | None = None, **over) -> dict:
    seat = {"kind": "claude", "provider_id": pid} if pid is not None else {"kind": "copilot"}
    return {"id": "web1", "label": "网页预设", "coordinator": seat,
            "roles": [{"name": "analyst", "agent": seat}]} | over


def _validate(body: dict, mode: str = "create", user=ADMIN):
    return client.post(f"{URL}/validate", params={"mode": mode}, headers=_auth(user), json=body)


def _confirmed(body: dict, mode: str) -> dict:
    """``body`` with each claude seat's confirmation token from ``/validate`` (the UI's 确认 step)."""
    pins = {p["seat"]: p["token"] for p in _validate(body, mode).json().get("pins", [])}
    out = dict(body)
    if isinstance(out.get("coordinator"), dict) and "coordinator" in pins:
        out["coordinator"] = {**out["coordinator"], "pin": pins["coordinator"]}
    if isinstance(out.get("roles"), list):
        out["roles"] = [{**r, "agent": {**r["agent"], "pin": pins[f"role:{i}"]}}
                        if isinstance(r, dict) and f"role:{i}" in pins else r
                        for i, r in enumerate(out["roles"])]
    return out


def _create(body: dict, user=ADMIN):
    return client.post(URL, headers=_auth(user), json=_confirmed(body, "create"))


def _put(preset_id: str, body: dict, user=ADMIN):
    return client.put(f"{URL}/{preset_id}", headers=_auth(user), json=_confirmed(body, "update"))


async def test_an_admin_creates_edits_and_deletes_a_preset_with_a_provider_snapshot():
    pid = await _provider()
    resp = _create(_solo(pid))
    assert resp.status_code == 201, resp.text
    out = resp.json()
    assert (out["source"], out["status"], out["restricted"], out["members"]) == ("db", "ok", False, 1)
    assert out["coordinator"] == {"kind": "claude", "provider_id": pid, "model": "claude-sonnet",
                                  "base_url": "https://llm.example.com"}
    assert out["updated_by"] == ADMIN[0]
    listing = client.get(URL, headers=_auth(ADMIN))
    assert listing.json()["admin"] is True and listing.json()["limits"]["enabled"] is True
    assert [p["id"] for p in listing.json()["presets"]] == ["cfg", "web1"]
    assert listing.json()["providers"][0]["problem"] is None
    for text in (resp.text, listing.text):
        assert SECRET not in text and "api_key" not in text
    assert "web1" in trend_agent.agent_config().presets  # merged for every entry

    resp = _put("web1", _solo(pid, label="改名", max_rounds=2))
    assert resp.status_code == 200 and resp.json()["label"] == "改名" and resp.json()["max_rounds"] == 2
    assert client.put(f"{URL}/web1", headers=_auth(ADMIN), json=_solo(pid, id="other")).status_code == 422
    assert client.delete(f"{URL}/web1", headers=_auth(ADMIN)).status_code == 204
    assert "web1" not in trend_agent.agent_config().presets
    assert client.delete(f"{URL}/web1", headers=_auth(ADMIN)).status_code == 404


async def test_only_agent_admins_write_and_nobody_else_can_probe():
    assert _create(_solo()).status_code == 201
    writer = _auth(WRITER)
    for call in (lambda: client.post(URL, headers=writer, json=_solo(id="x")),
                 lambda: client.put(f"{URL}/web1", headers=writer, json=_solo()),
                 lambda: client.put(f"{URL}/nope", headers=writer, json=_solo()),
                 lambda: client.delete(f"{URL}/web1", headers=writer),
                 lambda: client.post(f"{URL}/web1/default", headers=writer),
                 lambda: client.post(f"{URL}/nope/disable", headers=writer),
                 lambda: client.post(f"{URL}/validate?mode=create", headers=writer, json=_solo())):
        resp = call()
        assert resp.status_code == 403 and resp.json()["detail"] == "仅 agent 管理员可管理 agent 预设"
    # A plain writer sees the summaries of what they may use, nothing more.
    listing = client.get(URL, headers=writer).json()
    assert listing == {"admin": False, "presets": [
        {"id": "cfg", "label": "配置预设", "restricted": False, "members": 1},
        {"id": "web1", "label": "网页预设", "restricted": False, "members": 1}]}


async def test_a_read_only_credential_is_403_and_sees_nothing():
    from app.crud.pat import create_pat
    from app.crud.user import get_user_by_username

    async with async_session() as db:
        user = await get_user_by_username(db, ADMIN[0])  # even an admin's read token
        _pat, token = await create_pat(db, user.id, "ro", scope="read")
    headers = {"Authorization": f"Bearer {token}"}
    assert client.post(URL, headers=headers, json=_solo()).status_code == 403
    assert client.get(URL, headers=headers).json() == {"admin": False, "presets": []}


def test_config_presets_are_read_only_and_their_ids_taken():
    headers = _auth(ADMIN)
    for call in (lambda: client.put(f"{URL}/cfg", headers=headers, json=_solo(id="cfg")),
                 lambda: client.delete(f"{URL}/cfg", headers=headers),
                 lambda: client.post(f"{URL}/cfg/default", headers=headers),
                 lambda: client.post(f"{URL}/cfg/disable", headers=headers)):
        resp = call()
        assert resp.status_code == 409 and ".env" in resp.json()["detail"]
    resp = _create(_solo(id="cfg"))
    assert resp.status_code == 409 and "服务端配置" in resp.json()["detail"]


def test_limits_and_shape_are_checked_by_validate_preset():
    headers = _auth(ADMIN)
    over = _validate(_solo(max_rounds=99, total_timeout=5000))
    assert over.status_code == 200 and over.json()["ok"] is False
    assert {(p["code"], p["path"]) for p in over.json()["problems"]} >= {
        ("max_rounds_over_limit", "max_rounds"), ("timeout_over_limit", "total_timeout")}
    assert over.json()["preset"] is None and over.json()["pins"] == []  # nothing echoed unless it saves
    assert _create(_solo(max_rounds=99)).status_code == 422
    assert _create(_solo(id="Bad Id")).status_code == 422
    assert _create(_solo(extra=1)).status_code == 422
    good = _validate(_solo())
    assert good.json()["ok"] is True and good.json()["problems"] == [] and good.json()["pins"] == []
    assert good.json()["preset"] | {"coordinator": None} == {
        "id": "web1", "label": "网页预设", "enabled": True, "restricted": False, "members": 1, "max_rounds": 2,
        "turn_timeout": good.json()["preset"]["turn_timeout"], "total_timeout": 600.0,
        "summary_timeout": 180.0, "start_timeout": 60.0, "coordinator": None,
        "roles": good.json()["preset"]["roles"]}
    assert good.json()["preset"]["coordinator"] == {"kind": "copilot"}
    assert [r["name"] for r in good.json()["preset"]["roles"]] == ["analyst"]
    assert client.get(URL, headers=headers).json()["presets"][-1]["id"] == "cfg"  # nothing saved


@pytest.mark.parametrize("make, code, reason", [
    (None, "provider_missing", "不存在"),
    (lambda: _provider(enabled=False), "provider_disabled", "已停用"),
    (lambda: _provider(protocol="openai"), "provider_protocol", "不是 anthropic 协议"),
    (lambda: _provider(key=""), "provider_no_key", "没有可用的 API key"),
], ids=["missing", "disabled", "openai", "no-key"])
async def test_a_claude_seat_needs_an_enabled_anthropic_provider_with_a_key(make, code, reason):
    pid = await make() if make is not None else 9999
    resp = _validate(_solo(pid))
    assert [(p["code"], p["path"]) for p in resp.json()["problems"]] == [
        (code, "coordinator"), (code, "roles[0].agent")]
    assert all(reason in p["message"] for p in resp.json()["problems"])
    resp = _create(_solo(pid))
    assert resp.status_code == 422 and reason in resp.json()["detail"] and SECRET not in resp.text


async def test_an_edited_provider_stops_the_preset_until_it_is_saved_again():
    pid = await _provider()
    assert _create(_solo(pid)).status_code == 201
    async with async_session() as db:
        row = await db.get(LlmProvider, pid)
        row.model = "claude-other"
        await db.commit()
    preset = next(p for p in client.get(URL, headers=_auth(ADMIN)).json()["presets"] if p["id"] == "web1")
    assert preset["status"] == "provider_changed"
    assert {p["code"] for p in preset["problems"]} == {"provider_changed"}
    assert preset["coordinator"]["model"] == "claude-sonnet"  # the pinned value, until saved again
    # The run-time check refuses it (no request is ever sent with the old pin).
    async with async_session() as db:
        stored = trend_agent.agent_config().presets["web1"]
        with pytest.raises(agent_core.ProviderMismatch):
            agent_core.check_providers(stored, await trend_agent._providers(db, stored))
    resp = _put("web1", _solo(pid))
    assert resp.json()["status"] == "ok" and resp.json()["coordinator"]["model"] == "claude-other"


async def test_one_default_and_deleting_it_falls_back_to_the_automatic_choice():
    headers = _auth(ADMIN)
    for pid in ("aa", "bb"):
        assert _create(_solo(id=pid)).status_code == 201
    assert client.post(f"{URL}/aa/default", headers=headers).json()["is_default"] is True
    assert client.post(f"{URL}/bb/default", headers=headers).json()["is_default"] is True
    async with async_session() as db:
        assert (await db.execute(select(func.count()).where(TrendAgentPreset.is_default.is_(True)))).scalar() == 1
    meta = client.get("/api/v1/trend-insight/meta", headers=headers).json()
    assert meta["default_agent_id"] == "bb" and {"cfg", "aa", "bb"} <= {a["id"] for a in meta["agents"]}
    assert client.get(URL, headers=headers).json()["default_agent_id"] == "bb"
    assert client.delete(f"{URL}/bb", headers=headers).status_code == 204
    meta = client.get("/api/v1/trend-insight/meta", headers=headers).json()
    assert meta["default_agent_id"] == "cfg"  # no web default: the first usable unrestricted preset


def _job(agent_id: str, *, enabled=True) -> dict:
    return {"name": "趋势任务", "job_name": "trend_insight_brief", "code": "A", "frequency": "1d",
            "trigger_kind": "fixed_time", "trigger_params": {"time": "15:05"},
            "params": {"summarizer": "agent", "agent_id": agent_id}, "channels": [], "enabled": enabled}


async def test_a_preset_named_by_a_job_cannot_be_deleted_or_disabled():
    headers = _auth(ADMIN)
    assert _create(_solo()).status_code == 201
    # The job form's choices and its save check read the web presets live.
    meta = client.get(f"{JOBS}/meta", headers=headers).json()
    spec = next(j for j in meta["job_names"] if j["name"] == "trend_insight_brief")
    field = next(f for f in spec["params"] if f["name"] == "agent_id")
    assert "web1" in [o["value"] for o in field["options"]]
    job = client.post(JOBS, headers=headers, json=_job("web1"))
    assert job.status_code in (200, 201), job.text
    for resp in (client.delete(f"{URL}/web1", headers=headers),
                 client.post(f"{URL}/web1/disable", headers=headers),
                 _put("web1", _solo(enabled=False))):
        assert resp.status_code == 409 and "趋势任务" in resp.json()["detail"]
    assert client.get(URL, headers=headers).json()["presets"][-1]["jobs"] == [
        {"id": job.json()["id"], "name": "趋势任务"}]


async def test_a_db_row_whose_id_a_config_preset_takes_is_shown_as_a_conflict_and_ignored():
    async with async_session() as db:
        db.add(TrendAgentPreset(id="cfg", label="冲突", enabled=True, restricted=False, is_default=True,
                                coordinator={"kind": "copilot"},
                                roles=[{"name": "analyst", "agent": {"kind": "copilot"}}],
                                max_rounds=1, turn_timeout=60, total_timeout=300, summary_timeout=120,
                                start_timeout=60, created_at=agent_now(), updated_at=agent_now()))
        await db.commit()
    rows = [p for p in client.get(URL, headers=_auth(ADMIN)).json()["presets"] if p["id"] == "cfg"]
    assert [(p["source"], p["conflict"], p["status"]) for p in rows] == [
        ("config", False, "ok"), ("db", True, "invalid")]
    config = trend_agent.agent_config()
    assert config.presets["cfg"].label == "配置预设" and config.source("cfg") == "config"
    assert config.default_id is None


def agent_now():
    from app.crud.trend_agent_preset import utcnow

    return utcnow()


async def test_the_scheduler_reads_the_current_preset_at_each_run(monkeypatch):
    headers = _auth(ADMIN)
    assert _create(_solo(max_rounds=1)).status_code == 201
    assert client.post(JOBS, headers=headers, json=_job("web1", enabled=False)).status_code in (200, 201)
    assert _put("web1", _solo(max_rounds=3)).status_code == 200
    trend_agent.reset_db_presets()  # another process: it never saw the edit through the web API
    seen = []

    async def make(db, preset, **kw):
        seen.append(preset)
        return FakeAgent()

    monkeypatch.setattr("app.services.scheduler.jobs.trend_insight.make_agent_summarizer", make)
    async with async_session() as db:
        ctx = JobContext(db=db, kline=FakeKline({"A": CHANGED}), settings=get_settings())
        await trend_insight_brief(ctx, None, code="A", frequency="1d", summarizer="agent", agent_id="web1")
    assert [(p.id, p.max_rounds) for p in seen] == [("web1", 3)]


async def _stamp(job_id: int):
    async with async_session() as db:
        row = await db.get(ScheduledJob, job_id)
        return row.run_requested_at, row.run_requested_by


async def test_making_a_preset_restricted_clears_only_the_runs_its_requester_may_not_start():
    headers = _auth(ADMIN)
    assert _create(_solo()).status_code == 201
    by_writer = client.post(JOBS, headers=_auth(WRITER), json=_job("web1")).json()
    by_admin = client.post(JOBS, headers=headers, json=_job("web1") | {"name": "管理员任务"}).json()
    assert client.post(f"{JOBS}/{by_writer['id']}/run", headers=_auth(WRITER)).status_code == 200
    assert client.post(f"{JOBS}/{by_admin['id']}/run", headers=headers).status_code == 200
    assert (await _stamp(by_writer["id"]))[1] == WRITER[0] and (await _stamp(by_admin["id"]))[1] == ADMIN[0]
    # A label edit or making it the default leaves both queued runs alone ...
    assert _put("web1", _solo(label="改名")).status_code == 200
    assert client.post(f"{URL}/web1/default", headers=headers).status_code == 200
    assert (await _stamp(by_writer["id"]))[0] is not None and (await _stamp(by_admin["id"]))[0] is not None
    # ... turning it restricted withdraws the writer's request, never the agent admin's.
    resp = _put("web1", _solo(restricted=True))
    assert resp.status_code == 200 and resp.json()["restricted"] is True
    assert await _stamp(by_writer["id"]) == (None, None)
    assert (await _stamp(by_admin["id"]))[1] == ADMIN[0]
    # ...and a plain writer can no longer see it.
    assert client.get(URL, headers=_auth(WRITER)).json()["presets"] == [
        {"id": "cfg", "label": "配置预设", "restricted": False, "members": 1}]


async def test_without_web_presets_the_settings_behaviour_is_unchanged():
    config = trend_agent.agent_config()
    assert config is trend_agent.settings_agent_config()
    async with async_session() as db:
        await trend_agent.refresh_agent_presets(db)
    assert trend_agent.agent_config() is trend_agent.settings_agent_config()


# ---- confirmation tokens (provider snapshot TOCTOU) -------------------------------------------


async def test_a_claude_seat_is_saved_only_with_the_snapshot_the_admin_confirmed():
    pid = await _provider()
    checked = _validate(_solo(pid)).json()
    assert [(p["seat"], p["provider_id"], p["model"], p["base_url"]) for p in checked["pins"]] == [
        ("coordinator", pid, "claude-sonnet", "https://llm.example.com"),
        ("role:0", pid, "claude-sonnet", "https://llm.example.com")]
    assert all(len(p["token"]) == 32 for p in checked["pins"]) and SECRET not in str(checked)
    # No token: refused, nothing pinned blindly.
    resp = client.post(URL, headers=_auth(ADMIN), json=_solo(pid))
    assert resp.status_code == 422 and "确认" in resp.json()["detail"]
    # The provider changes between the confirmation and the save: 409, re-confirm.
    confirmed = _confirmed(_solo(pid), "create")
    async with async_session() as db:
        (await db.get(LlmProvider, pid)).base_url = "https://other.example.com"
        await db.commit()
    resp = client.post(URL, headers=_auth(ADMIN), json=confirmed)
    assert resp.status_code == 409 and "重新" in resp.json()["detail"]
    assert client.get(URL, headers=_auth(ADMIN)).json()["presets"][-1]["id"] == "cfg"
    resp = _create(_solo(pid))
    assert resp.status_code == 201 and resp.json()["coordinator"]["base_url"] == "https://other.example.com"
    # A forged token is as good as none; the client can never set the pinned address itself.
    forged = _solo(pid, label="x")
    forged["coordinator"] = {**forged["coordinator"], "pin": "0" * 32, "base_url": "https://evil.example"}
    forged["roles"][0]["agent"] = forged["coordinator"]
    assert client.put(f"{URL}/web1", headers=_auth(ADMIN), json=forged).status_code == 409


# ---- /validate modes share the save rules -----------------------------------------------------


async def test_validate_takes_an_explicit_mode_with_the_saves_rules():
    headers = _auth(ADMIN)
    assert client.post(f"{URL}/validate", headers=headers, json=_solo()).status_code == 422  # mode required
    assert _validate(_solo(), "create").json()["ok"] is True
    def codes(body, mode):
        return [(p["code"], p["path"]) for p in _validate(body, mode).json()["problems"]]

    assert codes(_solo(), "update") == [("not_found", "id")]
    assert _create(_solo()).status_code == 201
    assert codes(_solo(), "create") == [("id_taken", "id")]
    assert _validate(_solo(), "update").json()["ok"] is True
    assert codes(_solo(id="cfg"), "update") == [("config_readonly", "id")]
    assert codes(_solo(id="cfg"), "create") == [("id_taken_config", "id")]
    assert client.post(JOBS, headers=headers, json=_job("web1")).status_code in (200, 201)
    assert codes(_solo(enabled=False), "update") == [("referenced_by_jobs", "enabled")]


async def test_a_db_row_shadowed_by_a_config_preset_may_only_be_deleted_or_unmarked():
    async with async_session() as db:
        db.add(TrendAgentPreset(id="cfg", label="冲突", enabled=True, restricted=False, is_default=True,
                                coordinator={"kind": "copilot"},
                                roles=[{"name": "analyst", "agent": {"kind": "copilot"}}],
                                max_rounds=1, turn_timeout=60, total_timeout=300, summary_timeout=120,
                                start_timeout=60, created_at=agent_now(), updated_at=agent_now()))
        await db.commit()
    headers = _auth(ADMIN)
    # a job naming "cfg" runs the .env preset: it does not hold the shadowed row
    assert client.post(JOBS, headers=headers, json=_job("cfg")).status_code in (200, 201)
    assert client.put(f"{URL}/cfg", headers=headers, json=_solo(id="cfg")).status_code == 409
    assert client.post(f"{URL}/cfg/default", headers=headers).status_code == 409
    resp = client.delete(f"{URL}/cfg/default", headers=headers)
    assert resp.status_code == 200 and resp.json()["is_default"] is False and resp.json()["conflict"] is True
    assert client.delete(f"{URL}/cfg", headers=headers).status_code == 204
    assert [p["source"] for p in client.get(URL, headers=headers).json()["presets"]] == ["config"]
    assert client.delete(f"{URL}/cfg", headers=headers).status_code == 409  # only the .env one is left


# ---- fail closed -------------------------------------------------------------------------------


async def _insert_raw(preset_id: str, *, restricted: bool, coordinator: str, roles: str, label="坏行") -> None:
    from sqlalchemy import text

    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO trend_agent_presets (id, label, enabled, restricted, is_default, coordinator, roles,"
            " max_rounds, turn_timeout, total_timeout, summary_timeout, start_timeout, created_at, updated_at)"
            " VALUES (:id, :label, 1, :r, 0, :c, :roles, 1, 60, 300, 120, 60, :now, :now)"),
            {"id": preset_id, "label": label, "r": restricted, "c": coordinator, "roles": roles, "now": agent_now()})
        await db.commit()


async def _agent_job_row(agent_id: str) -> int:
    """A job naming ``agent_id`` written straight to the table (as if saved when it was valid)."""
    async with async_session() as db:
        job = ScheduledJob(name="受限任务", job_name="trend_insight_brief", code="A", frequency="1d",
                           trigger_kind="fixed_time", trigger_params={"time": "15:05"},
                           params={"summarizer": "agent", "agent_id": agent_id}, channels=[], enabled=True)
        db.add(job)
        await db.commit()
        return job.id


async def test_a_restricted_preset_tightened_out_of_the_limits_still_guards_its_jobs(monkeypatch):
    two = _solo(id="deep", roles=[{"name": "trend", "agent": {"kind": "copilot"}},
                                  {"name": "risk", "agent": {"kind": "copilot"}}])
    assert _create(two).status_code == 201
    job_id = await _agent_job_row("deep")
    tighter = trend_agent.AgentConfig(agent_core.AgentLimits(enabled=True, max_roles=1),
                                      {"cfg": agent_core.AgentPreset.from_mapping(CONFIG_PRESET)})
    monkeypatch.setattr(trend_agent, "settings_agent_config", lambda: tighter)
    writer = _auth(WRITER)
    for resp in (client.post(f"{JOBS}/{job_id}/run", headers=writer),
                 client.put(f"{JOBS}/{job_id}", headers=writer, json={"name": "改名"}),
                 client.delete(f"{JOBS}/{job_id}", headers=writer)):
        assert resp.status_code == 403, resp.text
    assert "deep" not in trend_agent.agent_config().presets  # invalid: never run ...
    assert client.post(f"{JOBS}/{job_id}/run", headers=_auth(ADMIN)).status_code == 200  # ... but guarded


@pytest.mark.parametrize("restricted", [False, True])
async def test_a_corrupt_row_is_isolated_restricted_and_shown_without_its_content(restricted):
    marker = "SECRET-MARKER-42"
    assert _create(_solo()).status_code == 201
    await _insert_raw("broken", restricted=restricted, coordinator='{"kind": "claude", "x": "' + marker,
                      roles='{"not": "a list", "k": "' + marker + '"}')
    await _insert_raw("nulls", restricted=False, coordinator='{"kind": "claude", "provider_id": 1, '
                      '"base_url": "https://u:' + marker + '@h.example/?k=' + marker + '"}',
                      roles='[null, 3, {"name": "a", "agent": {"kind": "copilot", "junk": "' + marker + '"}}]')
    listing = client.get(URL, headers=_auth(ADMIN))
    assert listing.status_code == 200 and marker not in listing.text
    rows = {p["id"]: p for p in listing.json()["presets"] if p["source"] == "db"}
    assert rows["web1"]["status"] == "ok"  # the good row is unaffected
    assert rows["broken"] | {"updated_at": None, "created_at": None} == {
        "id": "broken", "label": "坏行", "enabled": True, "restricted": True, "members": 0,
        "coordinator": None, "roles": [], "max_rounds": 1, "turn_timeout": 60.0, "total_timeout": 300.0,
        "summary_timeout": 120.0, "start_timeout": 60.0, "source": "db", "is_default": False,
        "conflict": False, "status": "invalid", "jobs": [],
        "problems": [{"code": "invalid_shape", "path": "", "message": "配置结构无效"}],
        "created_at": None, "updated_at": None, "updated_by": None}
    assert rows["nulls"]["coordinator"] == {"kind": "claude", "provider_id": 1}  # unsafe address dropped
    assert rows["nulls"]["roles"] == [{"name": "a", "label": "", "focus": "", "agent": {"kind": "copilot"}}]
    assert {"broken", "nulls"} <= trend_agent._db_presets.restricted_ids  # unparsable: guarded
    job_id = await _agent_job_row("broken")
    assert client.post(f"{JOBS}/{job_id}/run", headers=_auth(WRITER)).status_code == 403


async def test_an_unreadable_preset_table_fails_closed(monkeypatch):
    from app.crud import trend_agent_preset as preset_crud

    assert _create(_solo()).status_code == 201
    web_job = await _agent_job_row("web1")
    rules = client.post(JOBS, headers=_auth(WRITER), json=_job("web1") | {
        "params": {"summarizer": "rules"}}).json()

    async def broken(*a, **kw):
        raise RuntimeError("disk I/O error at /secret/path")

    monkeypatch.setattr(preset_crud, "load_db_presets", broken)
    writer = _auth(WRITER)
    resp = client.post(f"{JOBS}/{web_job}/run", headers=writer)
    assert resp.status_code == 503 and "/secret" not in resp.text
    assert client.post(JOBS, headers=writer, json=_job("web1")).status_code == 503
    assert client.post(f"{JOBS}/{rules['id']}/run", headers=writer).status_code == 200  # rules: unaffected
    assert client.post(JOBS, headers=writer, json=_job("cfg")).status_code in (200, 201)  # .env: unaffected
    assert client.get(URL, headers=_auth(ADMIN)).status_code == 503
    assert "web1" not in trend_agent.agent_config().presets  # no stale snapshot
    # a writer's queued request of a web agent job waits (neither dispatched nor dropped)
    monkeypatch.undo()
    monkeypatch.setattr(trend_agent, "settings_agent_config", lambda: trend_agent.AgentConfig(
        agent_core.AgentLimits(enabled=True), {"cfg": agent_core.AgentPreset.from_mapping(CONFIG_PRESET)}))
    monkeypatch.setattr(get_settings(), "trend_agent_admins", [ADMIN[0]])
    assert client.post(f"{JOBS}/{web_job}/run", headers=writer).status_code == 200
    monkeypatch.setattr(preset_crud, "load_db_presets", broken)
    from tests.test_scheduled_job_panel_access import _scheduler

    scheduler, manager, _ = _scheduler()
    await manager.reconcile()
    assert not [j for j in scheduler.get_jobs() if j.id.startswith(f"run-{web_job}-")]
    assert (await _stamp(web_job)) == ((await _stamp(web_job))[0], WRITER[0])
    assert (await _stamp(web_job))[0] is not None


async def test_providers_with_credentials_in_the_address_are_not_echoed():
    async with async_session() as db:
        await provider_crud.create_provider(
            db, name="leaky", type="anthropic", protocol="anthropic",
            base_url="https://user:pw-MARK@llm.example.com/?token=MARK", api_key=SECRET, model="m", enabled=True)
    listing = client.get(URL, headers=_auth(ADMIN))
    assert "MARK" not in listing.text and SECRET not in listing.text
    assert listing.json()["providers"][0]["base_url"] is None and listing.json()["providers"][0]["problem"]


# ---- availability projection -------------------------------------------------------------------


async def test_a_preset_whose_provider_changed_is_neither_offered_nor_a_default():
    pid = await _provider()
    assert _create(_solo(pid)).status_code == 201
    headers = _auth(ADMIN)
    assert client.post(f"{URL}/web1/default", headers=headers).status_code == 200
    assert client.get("/api/v1/trend-insight/meta", headers=headers).json()["default_agent_id"] == "web1"
    async with async_session() as db:
        (await db.get(LlmProvider, pid)).model = "claude-other"
        await db.commit()
    meta = client.get("/api/v1/trend-insight/meta", headers=headers).json()
    assert meta["default_agent_id"] == "cfg"
    assert next(a for a in meta["agents"] if a["id"] == "web1")["enabled"] is False
    jobs_meta = client.get(f"{JOBS}/meta", headers=headers).json()
    spec = next(j for j in jobs_meta["job_names"] if j["name"] == "trend_insight_brief")
    options = next(f for f in spec["params"] if f["name"] == "agent_id")["options"]
    assert "web1" not in [o["value"] for o in options]
    assert client.post(JOBS, headers=headers, json=_job("web1")).status_code == 422
    listing = client.get(URL, headers=headers).json()
    assert (listing["default_agent_id"], listing["job_default_agent_id"]) == ("cfg", "cfg")


async def test_a_restricted_default_applies_to_admins_but_not_to_jobs():
    two = _solo(id="deep", roles=[{"name": "trend", "agent": {"kind": "copilot"}},
                                  {"name": "risk", "agent": {"kind": "copilot"}}])
    assert _create(two).status_code == 201
    headers = _auth(ADMIN)
    assert client.post(f"{URL}/deep/default", headers=headers).status_code == 200
    listing = client.get(URL, headers=headers).json()
    assert (listing["default_agent_id"], listing["job_default_agent_id"]) == ("deep", "cfg")


# ---- two-phase delete/disable against job saves -------------------------------------------------


async def _async_client():
    import httpx

    transport = httpx.ASGITransport(app=app)
    ac = httpx.AsyncClient(transport=transport, base_url="http://test")
    tokens = {}
    for user in (ADMIN, WRITER):
        resp = await ac.post("/api/v1/auth/login", data={"username": user[0], "password": user[1]})
        tokens[user] = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    return ac, tokens


# ---- lock-row serialization (two sessions, a real file database) ------------------------------


async def _interleave(monkeypatch, first, second):
    """Run ``first`` until it holds the preset lock (inside its transaction), start ``second`` --
    which must then wait on the database, not fail -- and let ``first`` finish. Returns both
    responses. Every transaction that reads preset state/references and writes on it takes the
    lock first, so whatever ``first`` checked is still true when it commits."""
    import asyncio

    from app.crud import trend_agent_preset as preset_crud

    original = preset_crud.lock_agent_presets
    held, go = asyncio.Event(), asyncio.Event()
    calls = 0

    async def paused(db):
        nonlocal calls
        calls += 1
        await original(db)
        if calls == 1:
            held.set()
            await go.wait()

    monkeypatch.setattr(preset_crud, "lock_agent_presets", paused)
    one = asyncio.ensure_future(first())
    await asyncio.wait_for(held.wait(), 10)
    two = asyncio.ensure_future(second())
    await asyncio.sleep(0.3)
    assert not two.done(), "the second writer must wait for the lock"
    go.set()
    return await asyncio.wait_for(one, 30), await asyncio.wait_for(two, 30)


async def _jobs_naming(preset_id: str) -> list[int]:
    async with async_session() as db:
        rows = (await db.execute(select(ScheduledJob))).scalars().all()
        return [j.id for j in rows if (j.params or {}).get("agent_id") == preset_id]


async def _row(preset_id: str):
    async with async_session() as db:
        return await db.get(TrendAgentPreset, preset_id)


@pytest.mark.parametrize("order", ["delete first", "enable first"])
async def test_deleting_a_preset_and_enabling_a_job_naming_it_serialize(monkeypatch, order):
    """A disabled job still names the preset: the delete is 409 in either order and both survive."""
    assert _create(_solo()).status_code == 201
    job = client.post(JOBS, headers=_auth(ADMIN), json=_job("web1", enabled=False)).json()
    ac, tokens = await _async_client()
    async with aclosing(ac):
        remove = lambda: ac.delete(f"{URL}/web1", headers=tokens[ADMIN])
        enable = lambda: ac.post(f"{JOBS}/{job['id']}/enable", headers=tokens[ADMIN])
        pair = (remove, enable) if order == "delete first" else (enable, remove)
        first, second = await _interleave(monkeypatch, *pair)
    deleted, enabled = (first, second) if order == "delete first" else (second, first)
    assert deleted.status_code == 409 and "趋势任务" in deleted.json()["detail"]
    assert enabled.status_code == 200
    assert (await _row("web1")) is not None and await _jobs_naming("web1") == [job["id"]]


@pytest.mark.parametrize("order", ["delete first", "create first"])
async def test_deleting_a_preset_and_creating_a_job_naming_it_serialize(monkeypatch, order):
    assert _create(_solo()).status_code == 201
    ac, tokens = await _async_client()
    async with aclosing(ac):
        remove = lambda: ac.delete(f"{URL}/web1", headers=tokens[ADMIN])
        create = lambda: ac.post(JOBS, headers=tokens[ADMIN], json=_job("web1"))
        pair = (remove, create) if order == "delete first" else (create, remove)
        first, second = await _interleave(monkeypatch, *pair)
    deleted, created = (first, second) if order == "delete first" else (second, first)
    if order == "delete first":
        assert deleted.status_code == 204 and created.status_code == 422
        assert (await _row("web1")) is None and await _jobs_naming("web1") == []
    else:
        assert created.status_code == 201 and deleted.status_code == 409
        assert (await _row("web1")).enabled is True and await _jobs_naming("web1") == [created.json()["id"]]


@pytest.mark.parametrize("order", ["disable first", "relabel first"])
async def test_a_disabling_put_and_another_put_serialize(monkeypatch, order):
    """A job names the preset: the disabling PUT is 409 (nothing written), the other PUT lands
    whole; no mixture of the two bodies and no lost update."""
    assert _create(_solo()).status_code == 201
    job = client.post(JOBS, headers=_auth(ADMIN), json=_job("web1")).json()
    rounds = (await _row("web1")).max_rounds
    off = _confirmed(_solo(enabled=False, label="停用", max_rounds=rounds + 1), "update")
    relabel = _confirmed(_solo(label="改名"), "update")
    ac, tokens = await _async_client()
    async with aclosing(ac):
        disable = lambda: ac.put(f"{URL}/web1", headers=tokens[ADMIN], json=off)
        rename = lambda: ac.put(f"{URL}/web1", headers=tokens[ADMIN], json=relabel)
        pair = (disable, rename) if order == "disable first" else (rename, disable)
        first, second = await _interleave(monkeypatch, *pair)
    disabled, renamed = (first, second) if order == "disable first" else (second, first)
    assert disabled.status_code == 409 and renamed.status_code == 200
    row = await _row("web1")
    assert (row.enabled, row.label, row.max_rounds) == (True, "改名", rounds)
    assert await _jobs_naming("web1") == [job["id"]]


@pytest.mark.parametrize("order", ["rebind first", "delete first"])
async def test_rebinding_a_job_and_deleting_its_new_preset_serialize(monkeypatch, order):
    assert _create(_solo()).status_code == 201
    assert _create(_solo(id="web2")).status_code == 201
    job = client.post(JOBS, headers=_auth(ADMIN), json=_job("web1")).json()
    ac, tokens = await _async_client()
    async with aclosing(ac):
        rebind = lambda: ac.put(f"{JOBS}/{job['id']}", headers=tokens[ADMIN],
                                json={"params": {"summarizer": "agent", "agent_id": "web2"}})
        remove = lambda: ac.delete(f"{URL}/web2", headers=tokens[ADMIN])
        pair = (rebind, remove) if order == "rebind first" else (remove, rebind)
        first, second = await _interleave(monkeypatch, *pair)
    rebound, deleted = (first, second) if order == "rebind first" else (second, first)
    if order == "rebind first":
        assert rebound.status_code == 200 and deleted.status_code == 409
        assert (await _row("web2")) is not None and await _jobs_naming("web2") == [job["id"]]
    else:
        assert deleted.status_code == 204 and rebound.status_code == 422
        assert (await _row("web2")) is None and await _jobs_naming("web1") == [job["id"]]


@pytest.mark.parametrize("action", ["put", "disable", "delete"])
@pytest.mark.parametrize("order", ["rebind first", "edit first"])
async def test_an_edit_racing_a_rebind_is_judged_on_the_row_it_writes(monkeypatch, action, order):
    """A rules job (no preset at all, so nothing to lock on before reading) is rebound by an agent
    admin to a restricted web preset while a plain writer edits/disables/deletes it. The writer's
    request re-reads the job under the preset lock: after the rebind it is a restricted agent job
    (403, nothing written); before it, the writer's change lands and the rebind applies on top."""
    two = _solo(id="deep", roles=[{"name": "trend", "agent": {"kind": "copilot"}},
                                  {"name": "risk", "agent": {"kind": "copilot"}}])
    assert _create(two).status_code == 201
    body = _job("deep") | {"params": {"summarizer": "rules"}}
    job = client.post(JOBS, headers=_auth(WRITER), json=body).json()
    ac, tokens = await _async_client()
    async with aclosing(ac):
        rebind = lambda: ac.put(f"{JOBS}/{job['id']}", headers=tokens[ADMIN],
                                json={"params": {"summarizer": "agent", "agent_id": "deep"}})
        url = f"{JOBS}/{job['id']}" + {"put": "", "disable": "/disable", "delete": ""}[action]
        edit = {"put": lambda: ac.put(url, headers=tokens[WRITER], json={"name": "改名"}),
                "disable": lambda: ac.post(url, headers=tokens[WRITER]),
                "delete": lambda: ac.delete(url, headers=tokens[WRITER])}[action]
        pair = (rebind, edit) if order == "rebind first" else (edit, rebind)
        first, second = await _interleave(monkeypatch, *pair)
    rebound, edited = (first, second) if order == "rebind first" else (second, first)
    async with async_session() as db:
        row = await db.get(ScheduledJob, job["id"])
    if order == "rebind first":
        assert rebound.status_code == 200 and edited.status_code == 403, edited.text
        assert row is not None and row.name == body["name"] and row.enabled
        assert row.params.get("agent_id") == "deep"
    elif action == "delete":
        assert edited.status_code == 204 and rebound.status_code == 404 and row is None
    else:
        assert edited.status_code == 200 and rebound.status_code == 200
        assert row.params.get("agent_id") == "deep"
        assert (row.name, row.enabled) == (("改名", True) if action == "put" else (body["name"], False))


# ---- permissions matrix and concurrency ---------------------------------------------------------

WRITES = [
    ("post", "", True), ("put", "/web1", True), ("delete", "/web1", False), ("post", "/web1/default", False),
    ("delete", "/web1/default", False), ("post", "/web1/enable", False), ("post", "/web1/disable", False),
    ("post", "/validate?mode=create", True),
]


async def _read_pat(user) -> dict:
    from app.crud.pat import create_pat
    from app.crud.user import get_user_by_username

    async with async_session() as db:
        row = await get_user_by_username(db, user[0])
        _pat, token = await create_pat(db, row.id, "ro", scope="read")
    return {"Authorization": f"Bearer {token}"}


def _write_kw(method: str, path: str, has_body: bool) -> dict:
    body = _solo(id="web2") if method == "post" and path == "" else _solo()
    return {"json": _confirmed(body, "create" if path in ("", "/validate?mode=create") else "update")} if has_body else {}


@pytest.mark.parametrize("who,expected", [("anonymous", 401), ("writer", 403), ("admin_read_pat", 403)])
async def test_every_write_endpoint_rejects_a_non_admin_caller(who, expected):
    if who != "anonymous":
        assert _create(_solo()).status_code == 201
    headers = {} if who == "anonymous" else _auth(WRITER) if who == "writer" else await _read_pat(ADMIN)
    for method, path, has_body in WRITES:
        resp = client.request(method.upper(), URL + path, headers=headers, **_write_kw(method, path, has_body))
        assert resp.status_code == expected, (method, path, resp.text)


@pytest.mark.parametrize("method,path,has_body", WRITES)
async def test_every_write_endpoint_serves_an_admin(method, path, has_body):
    assert _create(_solo()).status_code == 201
    resp = client.request(method.upper(), URL + path, headers=_auth(ADMIN), **_write_kw(method, path, has_body))
    assert resp.status_code in (200, 201, 204), resp.text


async def test_concurrent_creates_of_one_id_and_concurrent_defaults_leave_one():
    import asyncio

    ac, tokens = await _async_client()
    async with aclosing(ac):
        results = await asyncio.gather(*(ac.post(URL, headers=tokens[ADMIN], json=_solo(id="same"))
                                         for _ in range(4)))
        assert sorted(r.status_code for r in results).count(201) == 1
        assert all(r.status_code in (201, 409, 422) for r in results)
        for pid in ("aa", "bb", "cc"):
            assert (await ac.post(URL, headers=tokens[ADMIN], json=_solo(id=pid))).status_code == 201
        await asyncio.gather(*(ac.post(f"{URL}/{pid}/default", headers=tokens[ADMIN]) for pid in ("aa", "bb", "cc")))
    async with async_session() as db:
        assert (await db.execute(select(func.count()).where(TrendAgentPreset.is_default.is_(True)))).scalar() == 1


async def test_a_web_preset_made_restricted_is_refused_where_the_scheduler_uses_it():
    """End to end: a writer's queued run of a web preset job; the preset is made restricted directly
    in the table (no API clearing). The claim only dispatches; the run refuses at the point of use
    against the preset it read (``skipped``)."""
    from sqlalchemy import update

    from app.models.scheduled_job import JobRun
    from app.services.scheduler.runner import MANUAL_REFUSED
    from tests.test_scheduled_job_panel_access import _fire, _scheduler

    assert _create(_solo()).status_code == 201
    job = client.post(JOBS, headers=_auth(WRITER), json=_job("web1")).json()
    assert client.post(f"{JOBS}/{job['id']}/run", headers=_auth(WRITER)).status_code == 200
    async with async_session() as db:
        await db.execute(update(TrendAgentPreset).values(restricted=True))
        await db.commit()
    scheduler, manager, chained = _scheduler()
    assert await _fire(scheduler, manager, job["id"])
    assert await _stamp(job["id"]) == (None, None)
    async with async_session() as db:
        runs = (await db.execute(select(JobRun).where(JobRun.job_id == job["id"]))).scalars().all()
    assert [(r.status, r.error) for r in runs] == [("skipped", MANUAL_REFUSED)] and chained == []


# ---- bad rows × every entry (REST, job API, scheduler) -----------------------------------------


async def _insert_case(kind: str, restricted: bool) -> None:
    from sqlalchemy import text

    good_seat = '{"kind": "copilot"}'
    good_roles = '[{"name": "analyst", "agent": {"kind": "copilot"}}]'
    if kind == "bad_json":
        await _insert_raw("bad", restricted=restricted, coordinator='{"kind": ', roles="[")
        return
    await _insert_raw("bad", restricted=restricted, coordinator=good_seat, roles=good_roles)
    async with async_session() as db:
        if kind == "bad_date":
            await db.execute(text("UPDATE trend_agent_presets SET created_at = 'not-a-date', "
                                  "updated_at = 'x' WHERE id = 'bad'"))
        else:  # over the limits (max_rounds 3), yet open
            await db.execute(text("UPDATE trend_agent_presets SET max_rounds = 99 WHERE id = 'bad'"))
        await db.commit()


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("kind", ["bad_json", "bad_date", "over_limit"])
async def test_a_bad_row_is_isolated_and_guarded_at_every_entry(monkeypatch, kind, restricted):
    """One bad row never fails the table; anything not cleanly parsed, valid and open is guarded as
    restricted -- on REST, the job API and in the scheduler alike. A non-empty but unreadable
    timestamp makes the row invalid too (``timestamp_invalid``), yet it keeps its id and can be
    repaired with a PUT or deleted."""
    from app.services.scheduler import runner

    assert _create(_solo()).status_code == 201
    await _insert_case(kind, restricted)
    guarded = True
    listing = client.get(URL, headers=_auth(ADMIN))
    assert listing.status_code == 200
    rows = {p["id"]: p for p in listing.json()["presets"] if p["source"] == "db"}
    assert rows["web1"]["status"] == "ok"
    assert rows["bad"]["status"] == "invalid"
    assert rows["bad"]["restricted"] is guarded
    if kind == "bad_date":
        assert rows["bad"]["created_at"] is None and rows["bad"]["updated_at"] is None
        assert {(p["code"], p["path"]) for p in rows["bad"]["problems"]} == {
            ("timestamp_invalid", "created_at"), ("timestamp_invalid", "updated_at")}
        assert "bad" not in trend_agent.agent_config().presets
    assert ("bad" in trend_agent._db_presets.restricted_ids) is guarded

    # REST: the same 422 as an unknown id for a guarded row (no probing).
    writer = _auth(WRITER)
    rest = client.get("/api/v1/trend-insight/A", headers=writer, params={"summarizer": "agent", "agent_id": "bad"})
    unknown = client.get("/api/v1/trend-insight/A", headers=writer,
                         params={"summarizer": "agent", "agent_id": "nosuch"})
    if guarded:
        assert (rest.status_code, rest.json()) == (unknown.status_code, unknown.json()) == (
            422, {"detail": unknown.json()["detail"]})

    # job API: a writer may not run / edit a job naming a guarded row.
    job_id = await _agent_job_row("bad")
    assert client.post(f"{JOBS}/{job_id}/run", headers=writer).status_code == (403 if guarded else 200)

    # scheduler: a writer's manual run never reaches an agent with a guarded row.
    made = []

    async def make(db, preset, **kw):
        made.append(preset.id)
        return FakeAgent()

    monkeypatch.setattr("app.services.scheduler.jobs.trend_insight.make_agent_summarizer", make)
    from app.crud.user import get_user_by_username

    async with async_session() as db:
        writer_id = (await get_user_by_username(db, WRITER[0])).id
    rt = runner.JobRuntime(kline=FakeKline({"A": CHANGED}), settings=get_settings(), start_chained=lambda *a: None)
    await runner.run_job(job_id, rt, origin=runner.ManualOrigin(writer_id, WRITER[0]))
    assert made == ([] if guarded else ["bad"])
    # ... and the row stays fixable: an admin may repair it with a PUT, or delete it.
    if kind == "bad_date":
        assert _put("bad", _solo(id="bad", restricted=restricted)).status_code == 200
        fixed = {p["id"]: p for p in client.get(URL, headers=_auth(ADMIN)).json()["presets"]}["bad"]
        assert fixed["status"] == "ok" and fixed["created_at"] and fixed["updated_at"]
    async with async_session() as db:
        await db.execute(delete(ScheduledJob).where(ScheduledJob.id == job_id))
        await db.commit()
    assert client.delete(f"{URL}/bad", headers=_auth(ADMIN)).status_code == 204


# ---- confirmation tokens ------------------------------------------------------------------------


@pytest.mark.parametrize("token", ["0" * 31, "Z" * 32, 12345, "０" * 32])
async def test_a_malformed_token_is_422_not_500(token):
    pid = await _provider()
    body = _solo(pid)
    body["coordinator"] = {**body["coordinator"], "pin": token}
    body["roles"][0]["agent"] = body["coordinator"]
    resp = client.post(URL, headers=_auth(ADMIN), json=body)
    assert resp.status_code == 422, resp.text


@pytest.mark.parametrize("change", ["disabled", "protocol", "no key", "deleted", "model"])
async def test_a_provider_changed_or_unusable_after_confirming_is_409(change):
    pid = await _provider()
    confirmed = _confirmed(_solo(pid), "create")
    async with async_session() as db:
        row = await db.get(LlmProvider, pid)
        if change == "disabled":
            row.enabled = False
        elif change == "protocol":
            row.protocol = "openai"
        elif change == "no key":
            row.api_key = ""
        elif change == "model":
            row.model = "claude-other"
        else:
            await db.delete(row)
        await db.commit()
    resp = client.post(URL, headers=_auth(ADMIN), json=confirmed)
    assert resp.status_code == 409, resp.text
    assert SECRET not in resp.text


async def test_tokens_bind_the_preset_and_seat_expire_and_ignore_key_rotation(monkeypatch):
    import time

    from app.crud import trend_agent_preset as preset_crud

    pid = await _provider()
    # Issued for web1: not valid for another preset id.
    other = _confirmed(_solo(pid), "create") | {"id": "web2"}
    assert client.post(URL, headers=_auth(ADMIN), json=other).status_code == 409
    # The coordinator's token is not the member's.
    two = _confirmed(_solo(pid), "create")
    two["roles"][0]["agent"] = {**two["roles"][0]["agent"], "pin": two["coordinator"]["pin"]}
    assert client.post(URL, headers=_auth(ADMIN), json=two).status_code == 409
    # Expired (issued 11 minutes ago for exactly this snapshot).
    old = _solo(pid)
    stamp = time.time() - preset_crud.PIN_TTL_S - 60
    seat = {"kind": "claude", "provider_id": pid}
    old["coordinator"] = seat | {"pin": preset_crud.pin_token(
        "web1", "coordinator", pid, "https://llm.example.com", "claude-sonnet", now=stamp)}
    old["roles"][0]["agent"] = seat | {"pin": preset_crud.pin_token(
        "web1", "role:analyst", pid, "https://llm.example.com", "claude-sonnet", now=stamp)}
    assert client.post(URL, headers=_auth(ADMIN), json=old).status_code == 409
    # A key-only rotation keeps a confirmation valid (the key is never pinned).
    fresh = _confirmed(_solo(pid), "create")
    async with async_session() as db:
        await provider_crud.update_provider(db, await db.get(LlmProvider, pid), api_key="sk-rotated-key")
    resp = client.post(URL, headers=_auth(ADMIN), json=fresh)
    assert resp.status_code == 201, resp.text
    assert "sk-rotated-key" not in resp.text


# ---- REST while the web presets cannot be read ---------------------------------------------------


async def test_rest_answers_one_503_for_any_web_id_while_the_presets_are_unread(monkeypatch):
    from app.crud import trend_agent_preset as preset_crud

    two = _solo(id="deep", roles=[{"name": "trend", "agent": {"kind": "copilot"}},
                                  {"name": "risk", "agent": {"kind": "copilot"}}])
    assert _create(_solo()).status_code == 201 and _create(two).status_code == 201

    async def broken(*a, **kw):
        raise RuntimeError("disk I/O error at /secret/path")

    monkeypatch.setattr(preset_crud, "load_db_presets", broken)
    answers = []
    for user in (WRITER, ADMIN):
        for agent_id in ("web1", "deep", "nosuch"):
            resp = client.get("/api/v1/trend-insight/A", headers=_auth(user),
                              params={"summarizer": "agent", "agent_id": agent_id})
            answers.append((resp.status_code, resp.text))
    assert len(set(answers)) == 1 and answers[0][0] == 503 and "/secret" not in answers[0][1]
    # A read-only credential is still the generic 403 first.
    resp = client.get("/api/v1/trend-insight/A", headers=await _read_pat(ADMIN),
                      params={"summarizer": "agent", "agent_id": "web1"})
    assert resp.status_code == 403


# ---- one whitelist DTO for every response --------------------------------------------------------


async def test_no_response_echoes_markers_from_providers_pins_presets_or_problems():
    marker = "LEAK-MARK-77"
    good = await _provider()
    leaky = await _provider("leaky")
    async with async_session() as db:
        (await db.get(LlmProvider, leaky)).base_url = f"https://u:{marker}@llm.example.com/?t={marker}"
        await db.commit()
    headers = _auth(ADMIN)
    texts = [client.get(URL, headers=headers).text]
    # problems: an unsafe provider, bad kinds/values carrying the marker -- codes and paths only
    bad = _solo(good, id=f"x-{marker}".lower()[:30], label="ok")
    bad["coordinator"] = {"kind": "claude", "provider_id": leaky, "model": marker, "junk": marker}
    bad["roles"] = [{"name": marker, "focus": "f", "agent": {"kind": marker}}]
    checked = _validate(bad)
    assert checked.json()["ok"] is False and checked.json()["preset"] is None and checked.json()["pins"] == []
    assert all(set(p) == {"code", "path", "message"} for p in checked.json()["problems"])
    texts.append(checked.text)
    # pins and the normalised preset of a valid draft, then the save responses
    texts.append(_validate(_solo(good)).text)
    created = _create(_solo(good))
    assert created.status_code == 201
    texts += [created.text, _put("web1", _solo(good, label="改")).text]
    async with async_session() as db:  # a stored row whose JSON carries extra keys
        row = await db.get(TrendAgentPreset, "web1")
        row.coordinator = {**row.coordinator, "extra": marker, "base_url": f"https://u:{marker}@h.example"}
        await db.commit()
    texts.append(client.get(URL, headers=headers).text)
    for t in texts:
        assert marker not in t and marker.lower() not in t and SECRET not in t, t
