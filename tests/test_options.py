"""CN ETF option symbol parsing, sync, and chain building."""

import json
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.main import app
import app.services.options as options_svc
from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType
from app.services.options import (
    OptionChain,
    ParsedSymbol,
    parse_option_symbol,
)

USER = ("optsyncuser", "syncpass123")
_FIXTURE = Path(__file__).parent / "fixtures" / "etf_option_symbols.json"

# HTTP-layer smoke tests mirror test_market_quote: a module-level TestClient
# plus a login helper. The app reads/writes the same test DB as the service
# tests (conftest points DATABASE_URL at data/test.db before app import).
options_client = TestClient(app)


def _auth_headers() -> dict[str, str]:
    resp = options_client.post(
        "/api/v1/auth/login",
        data={"username": USER[0], "password": USER[1]},
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


class _FakeBackend:
    """Stand-in for the tdx backend returning a canned member DataFrame."""

    def __init__(self, members: pd.DataFrame):
        self._members = members

    def get_members(self, domain: str):
        assert domain == "cn_etf_option"
        return self._members


def _members(rows: list[tuple[str, str]]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["code", "name"])


class _RaisingBackend:
    """Stand-in for a tdx backend that can't be reached."""

    def get_members(self, domain: str):
        raise ConnectionError(f"tdx unreachable ({domain})")


@pytest.fixture
async def user_id():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Group, Holding

    await init_db()
    async with async_session() as session:
        await session.execute(delete(InstrumentGroupLink))
        await session.execute(delete(Holding))
        await session.execute(delete(Group))
        await session.execute(delete(Instrument))
        await session.commit()
        user = await get_user_by_username(session, USER[0])
        if user is None:
            user = await create_user(session, USER[0], USER[1])
        return user.id


# ---------------------------------------------------------------------------
# parse_option_symbol
# ---------------------------------------------------------------------------


class TestParse:
    def test_standard_symbol(self):
        p = parse_option_symbol("创业板ETF购9月3900")
        assert p == ParsedSymbol("创业板ETF", "购", "9", "", "3900")

    def test_put_with_digit_prefixed_underlying(self):
        p = parse_option_symbol("50ETF沽12月2500")
        assert p == ParsedSymbol("50ETF", "沽", "12", "", "2500")

    def test_returns_none_for_non_option(self):
        assert parse_option_symbol("not an option") is None
        assert parse_option_symbol("沪深300ETF") is None

    def test_fixture_all_parse_into_expected_underlying_set(self):
        """The captured 1108-symbol corpus parses with zero failures.

        Regression guard: any naming change (e.g. a new weekly format) surfaces
        here as a parse miss or a changed underlying set.
        """
        records = json.loads(_FIXTURE.read_text(encoding="utf-8"))
        parsed = [parse_option_symbol(r["name"]) for r in records]
        assert all(p is not None for p in parsed), "every fixture symbol must parse"

        underlyings = {p.underlying for p in parsed}
        assert underlyings == {
            "科创50",
            "科创板50",
            "创业板ETF",
            "深证100ETF",
            "中证500ETF",
            "500ETF",
            "300ETF",
            "50ETF",
            "沪深300ETF",
        }

        # Calls and puts balance (each strike has both).
        calls = sum(1 for p in parsed if p.cp == "购")
        puts = sum(1 for p in parsed if p.cp == "沽")
        assert calls == puts == 554


# ---------------------------------------------------------------------------
# sync_options
# ---------------------------------------------------------------------------


async def _codes(user_id: int) -> set[str]:
    from app.core.database import async_session

    async with async_session() as session:
        return set((await session.execute(select(Instrument.code))).scalars().all())


async def test_sync_inserts_new_options(monkeypatch, user_id):
    from app.core.database import async_session

    monkeypatch.setattr(
        options_svc,
        "_get_tdx_backend",
        lambda: _FakeBackend(
            _members(
                [
                    ("90007351.SZ", "创业板ETF购9月3900"),
                    ("90007404.SZ", "深证100ETF沽12月3700"),
                    ("90007070.SZ", "创业板ETF购9月3000"),
                ]
            )
        ),
    )

    async with async_session() as session:
        result = await options_svc.sync_options(session, user_id)

    assert result == options_svc.SyncResult(added=3, kept=0, removed=0, total=3)
    assert await _codes(user_id) == {"90007351.SZ", "90007404.SZ", "90007070.SZ"}


async def test_sync_keeps_existing_and_prunes_stale(monkeypatch, user_id):
    from app.core.database import async_session
    from app.crud import instrument as instrument_crud

    async with async_session() as session:
        # 90007351.SZ is kept (still remote); 90009999.SZ is stale (pruned).
        await instrument_crud.create_instrument(
            session, user_id, InstrumentType.OPTION, "90007351.SZ", "创业板ETF购9月3900"
        )
        await instrument_crud.create_instrument(
            session, user_id, InstrumentType.OPTION, "90009999.SZ", "已摘牌期权"
        )

    monkeypatch.setattr(
        options_svc,
        "_get_tdx_backend",
        lambda: _FakeBackend(
            _members(
                [
                    ("90007351.SZ", "创业板ETF购9月3900"),  # kept
                    ("90007070.SZ", "创业板ETF购9月3000"),  # added
                ]
            )
        ),
    )

    async with async_session() as session:
        result = await options_svc.sync_options(session, user_id)

    assert result == options_svc.SyncResult(added=1, kept=1, removed=1, total=2)
    assert await _codes(user_id) == {"90007351.SZ", "90007070.SZ"}


async def test_sync_aborts_on_fetch_failure(monkeypatch, user_id):
    from app.core.database import async_session
    from app.crud import instrument as instrument_crud

    async with async_session() as session:
        await instrument_crud.create_instrument(
            session, user_id, InstrumentType.OPTION, "90007351.SZ", "创业板ETF购9月3900"
        )

    monkeypatch.setattr(options_svc, "_get_tdx_backend", lambda: _RaisingBackend())

    async with async_session() as session:
        with pytest.raises(RuntimeError):
            await options_svc.sync_options(session, user_id)

    # Nothing deleted -- the outage must not look like a mass delisting.
    assert await _codes(user_id) == {"90007351.SZ"}


async def test_sync_normalises_backend_acquisition_failure(monkeypatch):
    """A non-RuntimeError failure acquiring the backend is normalised to
    RuntimeError so the API returns 503, not a raw 500."""
    from app.core.database import async_session
    from core_data.registry import BackendRegistry

    def _boom(_name: str):
        raise ValueError("backend construction blew up")

    monkeypatch.setattr(BackendRegistry, "get", _boom)

    async with async_session() as session:
        with pytest.raises(RuntimeError):
            await options_svc.sync_options(session, user_id=1)


async def test_sync_aborts_when_remote_empty_with_local(monkeypatch, user_id):
    from app.core.database import async_session
    from app.crud import instrument as instrument_crud

    async with async_session() as session:
        await instrument_crud.create_instrument(
            session, user_id, InstrumentType.OPTION, "90007351.SZ", "创业板ETF购9月3900"
        )

    monkeypatch.setattr(
        options_svc, "_get_tdx_backend", lambda: _FakeBackend(_members([]))
    )

    async with async_session() as session:
        with pytest.raises(RuntimeError):
            await options_svc.sync_options(session, user_id)

    assert await _codes(user_id) == {"90007351.SZ"}


# ---------------------------------------------------------------------------
# build_chain
# ---------------------------------------------------------------------------


async def test_build_chain_groups_by_underlying_month_callput(monkeypatch, user_id):
    from app.core.database import async_session
    from app.crud import instrument as instrument_crud

    async with async_session() as session:
        for code, name in [
            ("90007351.SZ", "创业板ETF购9月3900"),
            ("90007070.SZ", "创业板ETF购9月3000"),
            ("90007714.SZ", "创业板ETF沽9月4700"),
            ("90007235.SZ", "沪深300ETF购9月4200"),
            ("90007096.SZ", "沪深300ETF沽12月4500"),
        ]:
            await instrument_crud.create_instrument(
                session, user_id, InstrumentType.OPTION, code, name
            )

    async with async_session() as session:
        chain: OptionChain = await options_svc.build_chain(session, user_id)

    underlyings = {u.underlying for u in chain.underlyings}
    assert underlyings == {"创业板ETF", "沪深300ETF"}

    cyb = next(u for u in chain.underlyings if u.underlying == "创业板ETF")
    assert [e.month for e in cyb.expiries] == ["9"]
    sept = cyb.expiries[0]
    # Strikes sorted ascending within each side.
    assert [c.strike for c in sept.calls] == ["3000", "3900"]
    assert [c.strike for c in sept.puts] == ["4700"]
    assert sept.calls[1].code == "90007351.SZ"
    assert sept.calls[1].name == "创业板ETF购9月3900"

    hs300 = next(u for u in chain.underlyings if u.underlying == "沪深300ETF")
    # Months are numerically ordered (9 before 12), not lexicographic.
    assert [e.month for e in hs300.expiries] == ["9", "12"]


# ---------------------------------------------------------------------------
# HTTP layer (POST /options/sync, GET /options/chain)
# ---------------------------------------------------------------------------


class TestOptionsApi:
    def test_chain_empty_before_sync(self, user_id):
        resp = options_client.get("/api/v1/options/chain", headers=_auth_headers())
        assert resp.status_code == 200
        assert resp.json() == {"underlyings": []}

    def test_sync_then_chain_round_trip(self, monkeypatch, user_id):
        monkeypatch.setattr(
            options_svc,
            "_get_tdx_backend",
            lambda: _FakeBackend(
                _members(
                    [
                        ("90007351.SZ", "创业板ETF购9月3900"),
                        ("90007714.SZ", "创业板ETF沽9月4700"),
                    ]
                )
            ),
        )
        h = _auth_headers()

        sync = options_client.post("/api/v1/options/sync", headers=h)
        assert sync.status_code == 200
        assert sync.json() == {"added": 2, "kept": 0, "removed": 0, "total": 2}

        chain = options_client.get("/api/v1/options/chain", headers=h).json()
        assert [u["underlying"] for u in chain["underlyings"]] == ["创业板ETF"]
        sep = chain["underlyings"][0]["expiries"][0]
        assert sep["month"] == "9"
        assert [c["code"] for c in sep["calls"]] == ["90007351.SZ"]
        assert [p["code"] for p in sep["puts"]] == ["90007714.SZ"]

    def test_sync_503_when_tdx_unreachable(self, monkeypatch, user_id):
        monkeypatch.setattr(options_svc, "_get_tdx_backend", lambda: _RaisingBackend())
        resp = options_client.post("/api/v1/options/sync", headers=_auth_headers())
        assert resp.status_code == 503

    def test_chain_requires_auth(self, user_id):
        # No Authorization header -> 401, not the chain data.
        assert options_client.get("/api/v1/options/chain").status_code == 401
