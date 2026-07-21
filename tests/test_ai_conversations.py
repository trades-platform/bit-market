"""Tests for persisted AI conversations: CRUD, endpoints, and persistence."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app

client = TestClient(app)

USER = ("convuser", "convpass123456")
OTHER = ("convother", "convpass123456")


@pytest.fixture
async def seed():
    from app.core.database import async_session, init_db
    from app.crud import instrument as instrument_crud
    from app.crud.user import create_user, get_user_by_username
    from app.models.ai_conversation import AiConversation
    from app.models.instrument import Holding, Instrument, InstrumentType

    await init_db()
    async with async_session() as session:
        await session.execute(delete(AiConversation))
        await session.execute(delete(Holding))
        await session.execute(delete(Instrument))
        await session.commit()
        ids = {}
        for username, password in (USER, OTHER):
            user = await get_user_by_username(session, username)
            if user is None:
                user = await create_user(session, username, password)
            await instrument_crud.create_instrument(
                session, user.id, InstrumentType.ETF, "588000", "科创50"
            )
            ids[username] = user.id
        yield ids


def auth_headers(creds=USER) -> dict[str, str]:
    resp = client.post("/api/v1/auth/login", data={"username": creds[0], "password": creds[1]})
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _mock_stream(monkeypatch, *, tokens=("结", "论"), fail=False):
    """Patch the analysis endpoint's provider + agent to a canned stream."""
    from app.api import analysis as analysis_api

    async def _resolve(session, provider_id=None):
        return SimpleNamespace(system_prompt="", protocol="openai")

    async def _run_agent(**kwargs):
        yield {"event": "status", "data": {"phase": "thinking", "round": 1}}
        for tok in tokens:
            yield {"event": "token", "data": {"text": tok}}
        if fail:
            yield {"event": "error", "data": {"message": "boom"}}
        else:
            yield {"event": "done", "data": {"rounds": 1, "tools_used": [], "usage": None}}

    monkeypatch.setattr(analysis_api, "resolve_provider", _resolve)
    monkeypatch.setattr(analysis_api, "run_agent", _run_agent)


def _analyze(messages, conversation_id=None, creds=USER):
    body = {"instrument_ids": [], "messages": messages}
    if conversation_id is not None:
        body["conversation_id"] = conversation_id
    return client.post("/api/v1/analysis/ai", json=body, headers=auth_headers(creds))


# --- Endpoint persistence -------------------------------------------------


def test_new_conversation_created_and_persisted(seed, monkeypatch):
    _mock_stream(monkeypatch)
    resp = _analyze([{"role": "user", "content": "分析下科创50"}])
    assert resp.status_code == 200
    assert "event: conversation" in resp.text

    convs = client.get("/api/v1/conversations", headers=auth_headers()).json()
    assert len(convs) == 1
    assert convs[0]["title"] == "分析下科创50"
    assert convs[0]["mode"] == "quick"

    detail = client.get(f"/api/v1/conversations/{convs[0]['id']}", headers=auth_headers()).json()
    assert detail["messages"][-1] == {"role": "assistant", "content": "结论"}


def test_resume_appends_turns(seed, monkeypatch):
    _mock_stream(monkeypatch)
    _analyze([{"role": "user", "content": "第一问"}])
    cid = client.get("/api/v1/conversations", headers=auth_headers()).json()[0]["id"]

    _mock_stream(monkeypatch, tokens=("追", "问"))
    resume = _analyze(
        [
            {"role": "user", "content": "第一问"},
            {"role": "assistant", "content": "结论"},
            {"role": "user", "content": "第二问"},
        ],
        conversation_id=cid,
    )
    assert resume.status_code == 200
    detail = client.get(f"/api/v1/conversations/{cid}", headers=auth_headers()).json()
    assert [m["content"] for m in detail["messages"]] == ["第一问", "结论", "第二问", "追问"]


def test_stream_failure_leaves_thread_unchanged(seed, monkeypatch):
    _mock_stream(monkeypatch)
    _analyze([{"role": "user", "content": "第一问"}])
    cid = client.get("/api/v1/conversations", headers=auth_headers()).json()[0]["id"]
    before = client.get(f"/api/v1/conversations/{cid}", headers=auth_headers()).json()["messages"]

    _mock_stream(monkeypatch, tokens=("半",), fail=True)
    _analyze(
        [
            {"role": "user", "content": "第一问"},
            {"role": "assistant", "content": "结论"},
            {"role": "user", "content": "第二问"},
        ],
        conversation_id=cid,
    )
    after = client.get(f"/api/v1/conversations/{cid}", headers=auth_headers()).json()["messages"]
    assert after == before


def test_resume_unknown_conversation_404(seed, monkeypatch):
    _mock_stream(monkeypatch)
    resp = _analyze([{"role": "user", "content": "x"}], conversation_id=999999)
    assert resp.status_code == 404


def test_failed_first_turn_creates_no_conversation(seed, monkeypatch):
    _mock_stream(monkeypatch, tokens=(), fail=True)
    resp = _analyze([{"role": "user", "content": "开场就失败"}])
    assert resp.status_code == 200  # stream opened, error delivered mid-stream
    convs = client.get("/api/v1/conversations", headers=auth_headers()).json()
    assert convs == []


# --- CRUD endpoints -------------------------------------------------------


async def _make_conversation(user_id: int, title="thread") -> int:
    from app.core.database import async_session
    from app.crud import ai_conversation as conv_crud

    async with async_session() as session:
        conv = await conv_crud.create_conversation(
            session,
            user_id=user_id,
            messages=[{"role": "user", "content": title}],
        )
        return conv.id


async def test_list_only_own(seed):
    await _make_conversation(seed[USER[0]], "mine")
    await _make_conversation(seed[OTHER[0]], "theirs")
    mine = client.get("/api/v1/conversations", headers=auth_headers()).json()
    assert [c["title"] for c in mine] == ["mine"]


async def test_patch_title_and_mode(seed):
    cid = await _make_conversation(seed[USER[0]])
    resp = client.patch(
        f"/api/v1/conversations/{cid}",
        json={"title": "新标题", "mode": "deep"},
        headers=auth_headers(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["title"] == "新标题" and body["mode"] == "deep"


async def test_delete_then_404(seed):
    cid = await _make_conversation(seed[USER[0]])
    assert client.delete(f"/api/v1/conversations/{cid}", headers=auth_headers()).status_code == 204
    assert client.get(f"/api/v1/conversations/{cid}", headers=auth_headers()).status_code == 404


async def test_non_owner_cannot_access(seed):
    cid = await _make_conversation(seed[USER[0]])
    other = auth_headers(OTHER)
    assert client.get(f"/api/v1/conversations/{cid}", headers=other).status_code == 404
    assert client.patch(
        f"/api/v1/conversations/{cid}", json={"title": "x"}, headers=other
    ).status_code == 404
    assert client.delete(f"/api/v1/conversations/{cid}", headers=other).status_code == 404
