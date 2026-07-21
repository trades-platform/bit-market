import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.crud import email_config as crud
from app.main import app
from app.models.email_config import EmailConfig

client = TestClient(app)

USER = ("emailconfiguser", "emailconfigpw123")


@pytest.fixture(autouse=True)
async def _seed_and_clean():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username

    await init_db()
    async with async_session() as session:
        await session.execute(delete(EmailConfig))
        await session.commit()
        if not await get_user_by_username(session, USER[0]):
            await create_user(session, USER[0], USER[1])


def auth_headers() -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login",
        data={"username": USER[0], "password": USER[1]},
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _session():
    from app.core.database import async_session

    return async_session()


# --- CRUD ----------------------------------------------------------------


async def test_first_config_becomes_default():
    async with await _session() as s:
        row = await crud.create_email_config(s, name="primary", smtp_host="a.com")
        assert row.is_default is True


async def test_single_default_invariant():
    async with await _session() as s:
        await crud.create_email_config(s, name="a", smtp_host="a.com")
        b = await crud.create_email_config(s, name="b", smtp_host="b.com", is_default=True)
        rows = await crud.list_email_configs(s)
        defaults = [r for r in rows if r.is_default]
        assert len(defaults) == 1
        assert defaults[0].id == b.id


async def test_duplicate_name_conflicts():
    from app.crud.exceptions import ConflictError

    async with await _session() as s:
        await crud.create_email_config(s, name="dup", smtp_host="a.com")
        with pytest.raises(ConflictError):
            await crud.create_email_config(s, name="dup", smtp_host="b.com")


async def test_password_encrypted_and_resolved():
    async with await _session() as s:
        row = await crud.create_email_config(s, name="p", smtp_host="a.com", smtp_password="s3cret-pw")
        assert row.smtp_password != "s3cret-pw"
        assert row.password_hint.endswith("t-pw")
    async with await _session() as s:
        smtp = await crud.resolve_smtp_config(s)
        assert smtp is not None
        assert smtp.smtp_password == "s3cret-pw"


async def test_blank_password_keeps_existing():
    async with await _session() as s:
        row = await crud.create_email_config(s, name="k", smtp_host="a.com", smtp_password="keepme-123")
    async with await _session() as s:
        row = await crud.get_email_config(s, row.id)
        await crud.update_email_config(s, row, smtp_host="b.com")
    async with await _session() as s:
        smtp = await crud.resolve_smtp_config(s)
        assert smtp.smtp_password == "keepme-123"
        assert smtp.smtp_host == "b.com"


async def test_resolve_by_name():
    async with await _session() as s:
        await crud.create_email_config(s, name="default-cfg", smtp_host="d.com", is_default=True)
        await crud.create_email_config(s, name="named-cfg", smtp_host="n.com")
    async with await _session() as s:
        assert (await crud.resolve_smtp_config(s)).smtp_host == "d.com"
        assert (await crud.resolve_smtp_config(s, name="named-cfg")).smtp_host == "n.com"
        assert await crud.resolve_smtp_config(s, name="missing") is None


async def test_delete_promotes_next_default():
    async with await _session() as s:
        a = await crud.create_email_config(s, name="a", smtp_host="a.com")
        await crud.create_email_config(s, name="b", smtp_host="b.com")
    async with await _session() as s:
        a = await crud.get_email_config(s, a.id)
        await crud.delete_email_config(s, a)
    async with await _session() as s:
        rows = await crud.list_email_configs(s)
        assert len(rows) == 1
        assert rows[0].is_default is True


async def test_update_unsetting_default_repromotes():
    # Unchecking "default" on the only default must not leave zero defaults.
    async with await _session() as s:
        a = await crud.create_email_config(s, name="a", smtp_host="a.com")
        await crud.create_email_config(s, name="b", smtp_host="b.com")
    async with await _session() as s:
        a = await crud.get_email_config(s, a.id)  # a is the default (first)
        await crud.update_email_config(s, a, is_default=False)
    async with await _session() as s:
        rows = await crud.list_email_configs(s)
        assert sum(1 for r in rows if r.is_default) == 1


# --- API ------------------------------------------------------------------


def test_list_requires_auth():
    resp = client.get("/api/v1/email-configs")
    assert resp.status_code == 401


def test_create_list_and_mask_password():
    resp = client.post(
        "/api/v1/email-configs",
        headers=auth_headers(),
        json={
            "name": "primary",
            "smtp_host": "smtp.example.com",
            "smtp_port": 465,
            "smtp_username": "mailer",
            "smtp_password": "topsecret",
            "security": "ssl",
            "recipients": ["one@example.com", "two@example.com"],
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["is_default"] is True  # first config
    assert body["security"] == "ssl"
    assert body["recipients"] == ["one@example.com", "two@example.com"]
    assert "smtp_password" not in body
    assert body["password_hint"].endswith("cret")

    listing = client.get("/api/v1/email-configs", headers=auth_headers())
    assert len(listing.json()) == 1


def test_update_and_set_default():
    a = client.post(
        "/api/v1/email-configs",
        headers=auth_headers(),
        json={"name": "a", "smtp_host": "a.com"},
    ).json()
    b = client.post(
        "/api/v1/email-configs",
        headers=auth_headers(),
        json={"name": "b", "smtp_host": "b.com"},
    ).json()

    resp = client.post(f"/api/v1/email-configs/{b['id']}/default", headers=auth_headers())
    assert resp.status_code == 200
    assert resp.json()["is_default"] is True

    listing = {c["id"]: c for c in client.get("/api/v1/email-configs", headers=auth_headers()).json()}
    assert listing[a["id"]]["is_default"] is False
    assert listing[b["id"]]["is_default"] is True


def test_delete_config():
    a = client.post(
        "/api/v1/email-configs",
        headers=auth_headers(),
        json={"name": "a", "smtp_host": "a.com"},
    ).json()
    resp = client.delete(f"/api/v1/email-configs/{a['id']}", headers=auth_headers())
    assert resp.status_code == 204
    assert client.get("/api/v1/email-configs", headers=auth_headers()).json() == []


def test_create_rejects_invalid_recipient():
    resp = client.post(
        "/api/v1/email-configs",
        headers=auth_headers(),
        json={"name": "x", "recipients": ["not-an-email"]},
    )
    assert resp.status_code == 422


def test_create_rejects_invalid_security():
    resp = client.post(
        "/api/v1/email-configs",
        headers=auth_headers(),
        json={"name": "x", "security": "tls"},
    )
    assert resp.status_code == 422


@pytest.mark.parametrize("port", [0, 65536])
def test_create_out_of_bounds_port_rejected(port):
    resp = client.post(
        "/api/v1/email-configs",
        headers=auth_headers(),
        json={"name": "x", "smtp_port": port},
    )
    assert resp.status_code == 422


# --- Connectivity test ----------------------------------------------------


def test_test_sends_with_saved_config(monkeypatch):
    sent: dict = {}

    async def fake_send_email(config, recipients, subject, body):
        sent["config"] = config
        sent["recipients"] = recipients

    monkeypatch.setattr("app.api.email_config.send_email", fake_send_email)
    cfg = client.post(
        "/api/v1/email-configs",
        headers=auth_headers(),
        json={
            "name": "p",
            "smtp_host": "smtp.example.com",
            "smtp_password": "pw",
            "recipients": ["team@example.com"],
        },
    ).json()
    resp = client.post(f"/api/v1/email-configs/{cfg['id']}/test", headers=auth_headers(), json={})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert sent["recipients"] == ["team@example.com"]
    assert sent["config"].smtp_password == "pw"


def test_test_override_recipient(monkeypatch):
    sent: dict = {}

    async def fake_send_email(config, recipients, subject, body):
        sent["recipients"] = recipients

    monkeypatch.setattr("app.api.email_config.send_email", fake_send_email)
    cfg = client.post(
        "/api/v1/email-configs",
        headers=auth_headers(),
        json={"name": "p", "smtp_host": "smtp.example.com", "recipients": ["team@example.com"]},
    ).json()
    resp = client.post(
        f"/api/v1/email-configs/{cfg['id']}/test",
        headers=auth_headers(),
        json={"to": "me@example.com"},
    )
    assert resp.status_code == 200
    assert sent["recipients"] == ["me@example.com"]


def test_test_not_ok_without_host():
    cfg = client.post(
        "/api/v1/email-configs",
        headers=auth_headers(),
        json={"name": "p", "recipients": ["team@example.com"]},
    ).json()
    resp = client.post(f"/api/v1/email-configs/{cfg['id']}/test", headers=auth_headers(), json={})
    assert resp.status_code == 200
    assert resp.json()["ok"] is False


def test_test_reports_send_failure(monkeypatch):
    async def boom(config, recipients, subject, body):
        raise RuntimeError("connection refused")

    monkeypatch.setattr("app.api.email_config.send_email", boom)
    cfg = client.post(
        "/api/v1/email-configs",
        headers=auth_headers(),
        json={"name": "p", "smtp_host": "smtp.example.com", "recipients": ["team@example.com"]},
    ).json()
    resp = client.post(f"/api/v1/email-configs/{cfg['id']}/test", headers=auth_headers(), json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert "connection refused" in body["message"]


def test_test_missing_config_404():
    resp = client.post("/api/v1/email-configs/99999/test", headers=auth_headers(), json={})
    assert resp.status_code == 404
