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
    from sqlalchemy import select

    from app.core.database import async_session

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

    resp = client.get("/api/v1/alerts", headers=auth_headers(), params={"unread_only": True})
    assert [a["payload"]["code"] for a in resp.json()] == ["2"]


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
    assert client.delete(f"/api/v1/alerts/{aid}", headers=auth_headers()).status_code == 404


async def test_batch_delete_alerts():
    a1 = await _add_alert({"code": "1"})
    a2 = await _add_alert({"code": "2"})
    a3 = await _add_alert({"code": "3"})
    client.post(f"/api/v1/alerts/{a1}/read", headers=auth_headers())

    # Duplicate and already-missing IDs are ignored; both read and unread selected rows are deleted.
    resp = client.post(
        "/api/v1/alerts/batch-delete",
        json={"ids": [a1, a3, a1, 999999]},
        headers=auth_headers(),
    )
    assert resp.status_code == 200
    assert resp.json() == {"deleted": 2}

    remaining = client.get("/api/v1/alerts", headers=auth_headers()).json()
    assert [a["id"] for a in remaining] == [a2]


async def test_batch_delete_validation_and_permissions():
    from app.core.database import async_session
    from app.crud.pat import create_pat
    from app.crud.user import get_user_by_username

    assert client.post("/api/v1/alerts/batch-delete", json={"ids": [1]}).status_code == 401
    assert (
        client.post("/api/v1/alerts/batch-delete", json={"ids": []}, headers=auth_headers()).status_code
        == 422
    )

    aid = await _add_alert({"code": "1"})
    async with async_session() as session:
        user = await get_user_by_username(session, USER[0])
        assert user is not None
        _pat, ro_token = await create_pat(session, user.id, "ro-alert", scope="read")

    resp = client.post(
        "/api/v1/alerts/batch-delete",
        json={"ids": [aid]},
        headers={"Authorization": f"Bearer {ro_token}"},
    )
    assert resp.status_code == 403
    assert len(client.get("/api/v1/alerts", headers=auth_headers()).json()) == 1


async def test_time_range_filter():
    from datetime import datetime

    # created_at is stored as naive UTC.
    await _add_alert_at({"code": "old"}, datetime(2026, 1, 1, 0, 0, 0))  # noqa: DTZ001
    await _add_alert_at({"code": "mid"}, datetime(2026, 6, 15, 12, 0, 0))  # noqa: DTZ001
    await _add_alert_at({"code": "new"}, datetime(2026, 12, 31, 0, 0, 0))  # noqa: DTZ001

    resp = client.get(
        "/api/v1/alerts",
        headers=auth_headers(),
        params={"start": "2026-05-01T00:00:00Z", "end": "2026-07-01T00:00:00Z"},
    )
    assert resp.status_code == 200
    codes = [a["payload"]["code"] for a in resp.json()]
    assert codes == ["mid"]


async def test_task_frequency_and_keyword_filters():
    headers = auth_headers()
    a_single = await _add_alert(
        {
            "job_name": "boll_band_touch",
            "job_display_name": "科技ETF监控",
            "code": "515000",
            "name": "科技ETF",
            "band": "upper",
            "frequency": "60m",
        }
    )
    a_group = await _add_alert(
        {
            "job_name": "ma_cross_candle",
            "job_display_name": "宽基交叉扫描",
            "matched": [
                {
                    "code": "510300",
                    "name": "沪深300ETF",
                    "pattern": "dead_bullish",
                    "frequency": "1d",
                },
                {
                    "code": "AAPL",
                    "name": "苹果",
                    "pattern": "dead_bullish",
                    "frequency": "1d",
                },
            ],
            "scanned": 10,
            "matched_count": 2,
        }
    )
    a_strategy = await _add_alert(
        {
            "job_name": "momentum_strategy",
            "job_display_name": "全天候轮动",
            "headline": "2026-11-26 · 目标 518880 黄金ETF 50% · 净值 1.1200",
            "notes": ["模拟盘: 收盘信号"],
            "matched": [
                {"code": "518880", "name": "黄金ETF", "frequency": "1d", "action": "买入"},
            ],
        }
    )

    def query_ids(**params) -> list[int]:
        resp = client.get("/api/v1/alerts", headers=headers, params=params)
        assert resp.status_code == 200
        return [a["id"] for a in resp.json()]

    # Filter by job_name (task type) and job_display_name (task instance).
    assert query_ids(job_name="momentum_strategy") == [a_strategy]
    assert query_ids(job_display_name="科技ETF监控") == [a_single]

    # Filter by frequency across both flat single-target and `matched` array shapes.
    assert query_ids(frequency="60m") == [a_single]
    assert query_ids(frequency="1d") == [a_strategy, a_group]
    assert query_ids(frequency="5m") == []

    # Keyword search: ASCII case-insensitive code, UTF-8 Chinese text, rendered enum/job labels,
    # multi-token AND, and SQL LIKE `%` escaping.
    assert query_ids(q="aapl") == [a_group]
    assert query_ids(q="沪深300") == [a_group]
    assert query_ids(q="死叉后阳线") == [a_group]
    assert query_ids(q="布林") == [a_single]
    assert query_ids(q="515000 上轨") == [a_single]
    assert query_ids(q="515000 下轨") == []
    assert query_ids(q="50%") == [a_strategy]

    # Filter options endpoint reflects stored distinct job types, tasks, frequencies, and presentation meta.
    opts = client.get("/api/v1/alerts/filter-options", headers=headers)
    assert opts.status_code == 200
    body = opts.json()
    assert set(body["job_names"]) == {"boll_band_touch", "ma_cross_candle", "momentum_strategy"}
    assert {t["job_display_name"] for t in body["tasks"]} == {
        "科技ETF监控",
        "宽基交叉扫描",
        "全天候轮动",
    }
    assert set(body["frequencies"]) == {"60m", "1d"}
    by_type = {jt["name"]: jt for jt in body["job_types"]}
    assert by_type["momentum_strategy"]["alerting"] is True
    assert len(by_type["momentum_strategy"]["hit_fields"]) > 0
    assert by_type["boll_band_touch"]["label"] == "布林轨触碰"
    assert isinstance(body["strategy_ids"], list)


async def test_alert_feed_indexes_eliminate_temp_btree_sort():
    from sqlalchemy import text

    from app.core.database import async_session

    async with async_session() as db:
        idx_rows = (await db.execute(text("PRAGMA index_list(alerts)"))).all()
        idx_names = {r[1] for r in idx_rows}
        assert "ix_alerts_created_at_id" in idx_names
        assert "ix_alerts_read_at_created_at_id" in idx_names

        for sql, params in (
            (
                (
                    "EXPLAIN QUERY PLAN SELECT id FROM alerts "
                    "WHERE created_at >= :s ORDER BY created_at DESC, id DESC LIMIT 200"
                ),
                {"s": "2026-01-01 00:00:00"},
            ),
            (
                (
                    "EXPLAIN QUERY PLAN SELECT id FROM alerts "
                    "WHERE read_at IS NULL AND created_at >= :s ORDER BY created_at DESC, id DESC LIMIT 200"
                ),
                {"s": "2026-01-01 00:00:00"},
            ),
            (
                "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM alerts WHERE read_at IS NULL",
                {},
            ),
        ):
            plan = " ".join(str(r[-1]) for r in (await db.execute(text(sql), params)).all())
            assert "ix_alerts_" in plan
            assert "USE TEMP B-TREE" not in plan


async def test_alert_conditional_etag_polling():
    headers = auth_headers()
    a1 = await _add_alert({"job_name": "momentum_strategy", "code": "510300"})

    r1 = client.get("/api/v1/alerts", headers=headers)
    assert r1.status_code == 200
    etag1 = r1.headers.get("etag")
    assert etag1 and etag1.startswith('W/"')

    # Unchanged DB + identical query -> 304 Not Modified with empty body.
    r_304 = client.get("/api/v1/alerts", headers={**headers, "If-None-Match": etag1})
    assert r_304.status_code == 304
    assert r_304.content == b""
    assert r_304.headers.get("etag") == etag1

    # Different filter signature with the same If-None-Match must NOT 304.
    r_diff_filter = client.get(
        "/api/v1/alerts",
        params={"unread_only": True},
        headers={**headers, "If-None-Match": etag1},
    )
    assert r_diff_filter.status_code == 200
    assert r_diff_filter.headers.get("etag") != etag1

    # Marking read invalidates ETag.
    client.post(f"/api/v1/alerts/{a1}/read", headers=headers)
    r_after_read = client.get("/api/v1/alerts", headers={**headers, "If-None-Match": etag1})
    assert r_after_read.status_code == 200
    etag2 = r_after_read.headers.get("etag")
    assert etag2 and etag2 != etag1

    # Inserting a new alert invalidates ETag again.
    a2 = await _add_alert({"job_name": "momentum_strategy", "code": "518880"})
    r_after_insert = client.get("/api/v1/alerts", headers={**headers, "If-None-Match": etag2})
    assert r_after_insert.status_code == 200
    assert [row["id"] for row in r_after_insert.json()] == [a2, a1]
    etag3 = r_after_insert.headers.get("etag")
    assert etag3 and etag3 != etag2

    # Deleting invalidates ETag again.
    client.delete(f"/api/v1/alerts/{a1}", headers=headers)
    r_after_del = client.get("/api/v1/alerts", headers={**headers, "If-None-Match": etag3})
    assert r_after_del.status_code == 200
    assert [row["id"] for row in r_after_del.json()] == [a2]
