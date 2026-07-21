import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.core.crypto import EncryptionError, decrypt, encrypt, mask_secret
from app.crud import llm_provider as crud
from app.crud.exceptions import ConflictError, ValidationError
from app.main import app
from app.models.llm_provider import LlmProvider

client = TestClient(app)

USER = ("llmuser", "llmpassword123")


@pytest.fixture(autouse=True)
async def _seed_and_clean():
    from app.core.database import async_session, engine, init_db
    from app.crud.user import create_user, get_user_by_username

    # Drop and recreate the providers table so schema changes (e.g. the
    # `protocol` column) are applied to the shared dev database.
    async with engine.begin() as conn:
        await conn.run_sync(LlmProvider.__table__.drop, checkfirst=True)
    await init_db()
    async with async_session() as session:
        await session.execute(delete(LlmProvider))
        await session.commit()
        if not await get_user_by_username(session, USER[0]):
            await create_user(session, USER[0], USER[1])


def auth_headers() -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login",
        data={"username": USER[0], "password": USER[1]},
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# --- Crypto helper -------------------------------------------------------


def test_crypto_round_trip():
    token = encrypt("sk-secret-1234")
    assert token != "sk-secret-1234"
    assert decrypt(token) == "sk-secret-1234"


def test_crypto_decrypt_garbage_raises():
    with pytest.raises(EncryptionError):
        decrypt("not-a-valid-token")


def test_mask_secret():
    assert mask_secret("sk-secret-1234").endswith("1234")
    assert "secret" not in mask_secret("sk-secret-1234")
    assert mask_secret("") == ""
    # A secret no longer than the visible tail is fully masked, never leaked.
    assert mask_secret("abcd") == "\u2022\u2022\u2022\u2022"
    assert "abc" not in mask_secret("abc")


# --- CRUD ----------------------------------------------------------------


async def _session():
    from app.core.database import async_session

    return async_session()


async def test_create_encrypts_and_lists():
    async with await _session() as s:
        p = await crud.create_provider(
            s, name="DS", type="deepseek", base_url="u", api_key="sk-abcd1234", model="deepseek-chat"
        )
        # Stored value is ciphertext, not the plaintext key.
        assert p.api_key != "sk-abcd1234"
        assert p.key_hint.endswith("1234")
        listed = await crud.list_providers(s)
        assert [x.id for x in listed] == [p.id]


async def test_update_preserves_key_when_omitted_replaces_when_given():
    async with await _session() as s:
        p = await crud.create_provider(
            s, name="DS", type="deepseek", base_url="u", api_key="sk-original", model="m"
        )
        original_cipher = p.api_key
        # Omit api_key -> key preserved.
        await crud.update_provider(s, p, base_url="u2")
        assert p.api_key == original_cipher
        # Provide api_key -> key replaced and re-encrypted.
        await crud.update_provider(s, p, api_key="sk-rotated-9999")
        assert p.api_key != original_cipher
        assert decrypt(p.api_key) == "sk-rotated-9999"
        assert p.key_hint.endswith("9999")


async def test_single_default_invariant():
    async with await _session() as s:
        a = await crud.create_provider(
            s, name="A", type="deepseek", base_url="u", api_key="k1", model="m", is_default=True
        )
        b = await crud.create_provider(
            s, name="B", type="deepseek", base_url="u", api_key="k2", model="m", is_default=True
        )
        await s.refresh(a)
        assert b.is_default is True
        assert a.is_default is False


async def test_disabling_default_clears_flag():
    async with await _session() as s:
        a = await crud.create_provider(
            s, name="A", type="deepseek", base_url="u", api_key="k1", model="m", is_default=True
        )
        await crud.update_provider(s, a, enabled=False)
        assert a.is_default is False


async def test_resolve_fallback_and_explicit_and_errors():
    async with await _session() as s:
        with pytest.raises(ValidationError):
            await crud.resolve_provider(s)  # none configured

        a = await crud.create_provider(
            s, name="A", type="deepseek", base_url="u", api_key="sk-default", model="m",
            is_default=True,
        )
        b = await crud.create_provider(
            s, name="B", type="openai", base_url="u", api_key="sk-other", model="m2",
        )
        # No id -> default, decrypted.
        resolved = await crud.resolve_provider(s)
        assert resolved.id == a.id
        assert resolved.api_key == "sk-default"
        # Explicit id.
        assert (await crud.resolve_provider(s, b.id)).model == "m2"
        # Disabled selection -> error.
        await crud.update_provider(s, b, enabled=False)
        with pytest.raises(ValidationError):
            await crud.resolve_provider(s, b.id)


async def test_duplicate_name_conflicts():
    async with await _session() as s:
        await crud.create_provider(
            s, name="dup", type="deepseek", base_url="u", api_key="k", model="m"
        )
        with pytest.raises(ConflictError):
            await crud.create_provider(
                s, name="dup", type="openai", base_url="u", api_key="k", model="m"
            )


# --- API -----------------------------------------------------------------


def _payload(**over) -> dict:
    base = {
        "name": "DeepSeek 对话",
        "type": "deepseek",
        "base_url": "https://api.deepseek.com",
        "api_key": "sk-test-1234",
        "model": "deepseek-chat",
        "temperature": 0.7,
        "system_prompt": "",
        "is_default": False,
        "enabled": True,
    }
    base.update(over)
    return base


def test_api_requires_auth():
    assert client.get("/api/v1/llm-providers").status_code == 401


def test_api_create_never_returns_key():
    h = auth_headers()
    resp = client.post("/api/v1/llm-providers", json=_payload(), headers=h)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert "api_key" not in body
    assert body["key_hint"].endswith("1234")


def test_api_list_and_get_mask_key():
    h = auth_headers()
    created = client.post("/api/v1/llm-providers", json=_payload(), headers=h).json()
    listing = client.get("/api/v1/llm-providers", headers=h).json()
    assert all("api_key" not in p for p in listing)
    got = client.get(f"/api/v1/llm-providers/{created['id']}", headers=h).json()
    assert "api_key" not in got
    assert got["key_hint"].endswith("1234")


def test_api_update_blank_key_preserves_hint():
    h = auth_headers()
    created = client.post("/api/v1/llm-providers", json=_payload(), headers=h).json()
    # Update without api_key keeps the same hint.
    resp = client.put(
        f"/api/v1/llm-providers/{created['id']}",
        json={"base_url": "https://new.example"},
        headers=h,
    )
    assert resp.status_code == 200
    assert resp.json()["key_hint"] == created["key_hint"]
    # Update with a new key changes the hint.
    resp = client.put(
        f"/api/v1/llm-providers/{created['id']}",
        json={"api_key": "sk-rotated-5678"},
        headers=h,
    )
    assert resp.json()["key_hint"].endswith("5678")


def test_api_set_default():
    h = auth_headers()
    a = client.post("/api/v1/llm-providers", json=_payload(name="A"), headers=h).json()
    b = client.post("/api/v1/llm-providers", json=_payload(name="B"), headers=h).json()
    client.post(f"/api/v1/llm-providers/{a['id']}/default", headers=h)
    resp = client.post(f"/api/v1/llm-providers/{b['id']}/default", headers=h)
    assert resp.status_code == 200 and resp.json()["is_default"] is True
    listing = {p["id"]: p for p in client.get("/api/v1/llm-providers", headers=h).json()}
    assert listing[a["id"]]["is_default"] is False


def test_api_duplicate_name_conflict():
    h = auth_headers()
    client.post("/api/v1/llm-providers", json=_payload(name="dup"), headers=h)
    resp = client.post("/api/v1/llm-providers", json=_payload(name="dup"), headers=h)
    assert resp.status_code == 409


def test_api_delete_and_404():
    h = auth_headers()
    created = client.post("/api/v1/llm-providers", json=_payload(), headers=h).json()
    assert client.delete(f"/api/v1/llm-providers/{created['id']}", headers=h).status_code == 204
    assert client.get(f"/api/v1/llm-providers/{created['id']}", headers=h).status_code == 404


# --- Protocol ------------------------------------------------------------


async def test_crud_protocol_defaults_and_persists():
    async with await _session() as s:
        default = await crud.create_provider(
            s, name="def", type="deepseek", base_url="u", api_key="sk-x", model="m"
        )
        assert default.protocol == "openai"
        claude = await crud.create_provider(
            s,
            name="claude",
            type="claude",
            protocol="anthropic",
            base_url="u",
            api_key="sk-y",
            model="claude-3",
        )
        assert claude.protocol == "anthropic"
        await crud.update_provider(s, default, protocol="anthropic")
        assert default.protocol == "anthropic"
        resolved = await crud.resolve_provider(s, claude.id)
        assert resolved.protocol == "anthropic"


def test_api_protocol_round_trip():
    h = auth_headers()
    created = client.post(
        "/api/v1/llm-providers",
        json=_payload(name="claude", protocol="anthropic"),
        headers=h,
    ).json()
    assert created["protocol"] == "anthropic"
    fetched = client.get(f"/api/v1/llm-providers/{created['id']}", headers=h).json()
    assert fetched["protocol"] == "anthropic"


def test_api_rejects_unknown_protocol():
    h = auth_headers()
    resp = client.post(
        "/api/v1/llm-providers", json=_payload(protocol="grpc"), headers=h
    )
    assert resp.status_code == 422


# --- Connectivity test ---------------------------------------------------


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = "body"

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> dict:
        return self._payload


def _patch_httpx(monkeypatch, *, response=None, raise_exc=None):
    """Replace httpx.AsyncClient with a fake that records the last request."""
    import httpx

    captured: dict = {}

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["headers"] = headers or {}
            captured["json"] = json or {}
            if raise_exc is not None:
                raise raise_exc
            return response

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    return captured


async def test_service_openai_success(monkeypatch):
    from app.services import llm_client

    captured = _patch_httpx(monkeypatch, response=_FakeResponse(200))
    result = await llm_client.test_connection(
        protocol="openai", base_url="https://api.deepseek.com", api_key="sk-1", model="m"
    )
    assert result.ok is True and result.status == 200
    assert captured["url"] == "https://api.deepseek.com/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-1"


async def test_service_anthropic_request_shape(monkeypatch):
    from app.services import llm_client

    captured = _patch_httpx(monkeypatch, response=_FakeResponse(200))
    result = await llm_client.test_connection(
        protocol="anthropic", base_url="https://api.anthropic.com/v1", api_key="sk-2", model="c"
    )
    assert result.ok is True
    assert captured["url"] == "https://api.anthropic.com/v1/messages"
    assert captured["headers"]["x-api-key"] == "sk-2"
    assert captured["headers"]["anthropic-version"] == "2023-06-01"


async def test_service_failure_does_not_raise(monkeypatch):
    from app.services import llm_client

    _patch_httpx(
        monkeypatch,
        response=_FakeResponse(401, {"error": {"message": "bad key"}}),
    )
    result = await llm_client.test_connection(
        protocol="openai", base_url="u", api_key="sk", model="m"
    )
    assert result.ok is False and result.status == 401
    assert "bad key" in result.message


async def test_service_network_error_does_not_raise(monkeypatch):
    import httpx

    from app.services import llm_client

    _patch_httpx(monkeypatch, raise_exc=httpx.ConnectError("no route"))
    result = await llm_client.test_connection(
        protocol="openai", base_url="u", api_key="sk", model="m"
    )
    assert result.ok is False and result.status is None


def test_api_test_draft(monkeypatch):
    from app.services import llm_client

    async def _fake(**kwargs):
        return llm_client.ConnectivityResult(True, 200, "连接成功")

    monkeypatch.setattr(
        "app.api.llm_provider.test_connection", _fake, raising=True
    )
    h = auth_headers()
    resp = client.post(
        "/api/v1/llm-providers/test",
        json={
            "protocol": "openai",
            "base_url": "https://api.deepseek.com",
            "api_key": "sk-test",
            "model": "deepseek-chat",
        },
        headers=h,
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "ok": True,
        "status": 200,
        "message": "连接成功",
        "tool_support": "unknown",
    }


def test_api_test_draft_requires_auth():
    resp = client.post(
        "/api/v1/llm-providers/test",
        json={"protocol": "openai", "base_url": "u", "api_key": "k", "model": "m"},
    )
    assert resp.status_code == 401


def test_api_test_saved(monkeypatch):
    from app.services import llm_client

    captured: dict = {}

    async def _fake(*, protocol, base_url, api_key, model):
        captured.update(protocol=protocol, api_key=api_key, model=model)
        return llm_client.ConnectivityResult(False, 401, "HTTP 401")

    monkeypatch.setattr("app.api.llm_provider.test_connection", _fake, raising=True)
    h = auth_headers()
    created = client.post(
        "/api/v1/llm-providers",
        json=_payload(name="saved", api_key="sk-stored-9999"),
        headers=h,
    ).json()
    resp = client.post(f"/api/v1/llm-providers/{created['id']}/test", headers=h)
    assert resp.status_code == 200
    assert resp.json()["ok"] is False and resp.json()["status"] == 401
    # The endpoint decrypts and forwards the stored key, not a placeholder.
    assert captured["api_key"] == "sk-stored-9999"


def test_api_test_saved_404(monkeypatch):
    h = auth_headers()
    assert client.post("/api/v1/llm-providers/999999/test", headers=h).status_code == 404


# --- Tool-support probe --------------------------------------------------


async def test_probe_openai_yes(monkeypatch):
    from app.services import llm_client

    payload = {"choices": [{"message": {"tool_calls": [{"id": "1"}]}}]}
    _patch_httpx(monkeypatch, response=_FakeResponse(200, payload))
    support = await llm_client._probe_tool_support(
        "openai", "https://api.deepseek.com", "sk-1", "m"
    )
    assert support == "yes"


async def test_probe_openai_no(monkeypatch):
    from app.services import llm_client

    payload = {"choices": [{"message": {"content": "hi"}}]}
    _patch_httpx(monkeypatch, response=_FakeResponse(200, payload))
    support = await llm_client._probe_tool_support(
        "openai", "https://api.deepseek.com", "sk-1", "m"
    )
    assert support == "no"


async def test_probe_openai_rejects_tools_is_no(monkeypatch):
    from app.services import llm_client

    _patch_httpx(monkeypatch, response=_FakeResponse(400, {"error": {"message": "no tools"}}))
    support = await llm_client._probe_tool_support(
        "openai", "https://api.deepseek.com", "sk-1", "m"
    )
    assert support == "no"


async def test_probe_transient_failure_is_unknown(monkeypatch):
    from app.services import llm_client

    for code in (429, 500, 503):
        _patch_httpx(monkeypatch, response=_FakeResponse(code))
        support = await llm_client._probe_tool_support(
            "openai", "https://api.deepseek.com", "sk-1", "m"
        )
        assert support == "unknown"


async def test_probe_error_is_unknown(monkeypatch):
    import httpx

    from app.services import llm_client

    _patch_httpx(monkeypatch, raise_exc=httpx.ConnectError("boom"))
    support = await llm_client._probe_tool_support(
        "openai", "https://api.deepseek.com", "sk-1", "m"
    )
    assert support == "unknown"


async def test_probe_anthropic_yes(monkeypatch):
    from app.services import llm_client

    payload = {"content": [{"type": "tool_use", "id": "t", "name": "noop", "input": {}}]}
    captured = _patch_httpx(monkeypatch, response=_FakeResponse(200, payload))
    support = await llm_client._probe_tool_support(
        "anthropic", "https://api.anthropic.com/v1", "sk-2", "c"
    )
    assert support == "yes"
    assert captured["url"] == "https://api.anthropic.com/v1/messages"
    assert captured["json"]["tools"][0]["name"] == "noop"


async def test_probe_anthropic_no(monkeypatch):
    from app.services import llm_client

    payload = {"content": [{"type": "text", "text": "hello"}]}
    _patch_httpx(monkeypatch, response=_FakeResponse(200, payload))
    support = await llm_client._probe_tool_support(
        "anthropic", "https://api.anthropic.com/v1", "sk-2", "c"
    )
    assert support == "no"


async def test_connection_success_probes_and_reports(monkeypatch):
    """A reachable provider whose model returns a tool call reports yes."""
    from app.services import llm_client

    payload = {"choices": [{"message": {"tool_calls": [{"id": "1"}]}}]}
    _patch_httpx(monkeypatch, response=_FakeResponse(200, payload))
    result = await llm_client.test_connection(
        protocol="openai", base_url="https://api.deepseek.com", api_key="sk-1", model="m"
    )
    assert result.ok is True
    assert result.tool_support == "yes"


async def test_connection_failure_skips_probe(monkeypatch):
    """Reachability failure short-circuits before the probe is attempted."""
    import httpx

    from app.services import llm_client

    calls = {"n": 0}

    class _CountingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            calls["n"] += 1
            return _FakeResponse(401, {"error": {"message": "bad key"}})

    monkeypatch.setattr(httpx, "AsyncClient", _CountingClient)
    result = await llm_client.test_connection(
        protocol="openai", base_url="u", api_key="sk", model="m"
    )
    assert result.ok is False
    assert result.tool_support == "unknown"
    # Only the reachability request was issued; no probe.
    assert calls["n"] == 1


