"""Tests for the in-app alert feed API and the ``db`` channel.

The job's identity is stamped onto the payload by the runner, before any channel
sees it, so the channel stores what it was given. It used to enrich the payload
itself, which left the email channel -- the one that never enriched -- rendering
``告警`` instead of the job's name.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.core.config import get_settings
from app.main import app
from app.models.scheduled_job import Alert, JobRun, ScheduledJob
from app.services.scheduler.channels.base import ChannelContext
from app.services.scheduler.channels.db import DbChannel

client = TestClient(app)

USER = ("alertuser", "alertpw12345")


@pytest.fixture(autouse=True)
async def _seed_and_clean():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username

    await init_db()
    async with async_session() as session:
        await session.execute(delete(Alert))
        await session.execute(delete(JobRun))
        await session.execute(delete(ScheduledJob))
        await session.commit()
        if not await get_user_by_username(session, USER[0]):
            await create_user(session, USER[0], USER[1])


def auth_headers() -> dict[str, str]:
    resp = client.post("/api/v1/auth/login", data={"username": USER[0], "password": USER[1]})
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _add_alert(payload: dict) -> int:
    from app.core.database import async_session

    async with async_session() as db:
        a = Alert(job_id=None, payload=payload)
        db.add(a)
        await db.commit()
        return a.id


async def _add_alert_at(payload: dict, created_at) -> int:
    from app.core.database import async_session

    async with async_session() as db:
        a = Alert(job_id=None, payload=payload, created_at=created_at)
        db.add(a)
        await db.commit()
        return a.id


# --- db channel enrichment ------------------------------------------------


async def test_db_channel_stores_the_payload_it_was_given():
    """Including the identity the runner stamped: a stored alert stays
    self-describing after its job row is deleted and `job_id` goes NULL."""
    from app.core.database import async_session
    from sqlalchemy import select

    stamped = {
        "job_name": "ma_streak",
        "job_display_name": "我的均线告警",
        "code": "600000",
        "streak": 3,
    }
    async with async_session() as db:
        ctx = ChannelContext(
            db=db,
            settings=get_settings(),
            job_id=None,
            job_name="ma_streak",
            job_display_name="我的均线告警",
            job_params={},
        )
        await DbChannel().send(stamped, ctx)
        await db.commit()
        rows = (await db.execute(select(Alert))).scalars().all()

    assert len(rows) == 1
    assert rows[0].payload == stamped


async def test_db_channel_does_not_mutate_the_payload():
    """The same dict goes to every channel; one must not edit it for the rest."""
    from app.core.database import async_session

    async with async_session() as db:
        ctx = ChannelContext(
            db=db,
            settings=get_settings(),
            job_id=None,
            job_name="j",
            job_display_name="d",
            job_params={},
        )
        original = {"code": "x"}
        await DbChannel().send(original, ctx)
        await db.commit()

    assert original == {"code": "x"}


# --- API ------------------------------------------------------------------


def test_list_requires_auth():
    assert client.get("/api/v1/alerts").status_code == 401


async def test_list_newest_first_with_job_identity():
    await _add_alert({"job_name": "ma_streak", "job_display_name": "A", "code": "1"})
    await _add_alert({"job_name": "ma_streak", "job_display_name": "B", "code": "2"})

    resp = client.get("/api/v1/alerts", headers=auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 2
    # Newest first (higher id / later created_at).
    assert body[0]["job_display_name"] == "B"
    assert body[0]["job_name"] == "ma_streak"
    assert body[0]["payload"]["code"] == "2"


async def test_unread_count_and_mark_read():
    aid = await _add_alert({"job_display_name": "A", "code": "1"})
    await _add_alert({"job_display_name": "B", "code": "2"})

    assert client.get("/api/v1/alerts/unread-count", headers=auth_headers()).json()["count"] == 2

    resp = client.post(f"/api/v1/alerts/{aid}/read", headers=auth_headers())
    assert resp.status_code == 200
    assert resp.json()["read_at"] is not None

    assert client.get("/api/v1/alerts/unread-count", headers=auth_headers()).json()["count"] == 1


async def test_unread_only_filter():
    aid = await _add_alert({"code": "1"})
    await _add_alert({"code": "2"})
    client.post(f"/api/v1/alerts/{aid}/read", headers=auth_headers())

    resp = client.get("/api/v1/alerts", headers=auth_headers(), params={"unread_only": True})
    codes = [a["payload"]["code"] for a in resp.json()]
    assert codes == ["2"]


async def test_read_all_and_clear_read():
    await _add_alert({"code": "1"})
    await _add_alert({"code": "2"})

    updated = client.post("/api/v1/alerts/read-all", headers=auth_headers()).json()["updated"]
    assert updated == 2
    assert client.get("/api/v1/alerts/unread-count", headers=auth_headers()).json()["count"] == 0

    removed = client.post("/api/v1/alerts/clear-read", headers=auth_headers()).json()["updated"]
    assert removed == 2
    assert client.get("/api/v1/alerts", headers=auth_headers()).json() == []


async def test_delete_alert():
    aid = await _add_alert({"code": "1"})
    assert client.delete(f"/api/v1/alerts/{aid}", headers=auth_headers()).status_code == 204
    assert client.get("/api/v1/alerts", headers=auth_headers()).json() == []


async def test_time_range_filter():
    from datetime import datetime

    # created_at is stored as naive UTC.
    await _add_alert_at({"code": "old"}, datetime(2026, 1, 1, 0, 0, 0))
    await _add_alert_at({"code": "mid"}, datetime(2026, 6, 15, 12, 0, 0))
    await _add_alert_at({"code": "new"}, datetime(2026, 12, 31, 0, 0, 0))

    resp = client.get(
        "/api/v1/alerts",
        headers=auth_headers(),
        params={"start": "2026-05-01T00:00:00Z", "end": "2026-07-01T00:00:00Z"},
    )
    assert resp.status_code == 200
    codes = [a["payload"]["code"] for a in resp.json()]
    assert codes == ["mid"]


def test_delete_missing_alert_404():
    assert client.delete("/api/v1/alerts/99999", headers=auth_headers()).status_code == 404
