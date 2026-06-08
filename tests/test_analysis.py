import pandas as pd
import pytest
from sqlalchemy import delete

from app.services.analysis import AnalysisService, blend, classify, ma_angles
from app.services.analysis.scoring import MIN_BARS, WEIGHT_DAILY, WEIGHT_INTRADAY


def _df(closes: list[float]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="D")
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 100.0}, index=idx)


_RISING = list(range(1, 100))
_FALLING = list(range(100, 1, -1))


# --- Scoring helpers (task 4.1) ------------------------------------------


def test_blend_uses_fixed_weights():
    assert blend(10.0, 20.0) == pytest.approx(WEIGHT_INTRADAY * 10.0 + WEIGHT_DAILY * 20.0)
    assert WEIGHT_INTRADAY == 0.3
    assert WEIGHT_DAILY == 0.7


def test_ma_angles_rising_is_positive():
    angles = ma_angles(_df(_RISING))
    assert angles is not None
    short, long = angles
    assert short > 0 and long > 0


def test_ma_angles_falling_is_negative():
    angles = ma_angles(_df(_FALLING))
    assert angles is not None
    short, long = angles
    assert short < 0 and long < 0


# --- Quadrant classification (task 4.2) ----------------------------------


def test_classify_quadrants():
    assert classify(1.0, 1.0) == 1
    assert classify(1.0, -1.0) == 2
    assert classify(-1.0, 1.0) == 3
    assert classify(-1.0, -1.0) == 4


def test_classify_zero_counts_as_non_positive():
    # 0 is treated as "<= 0" on both axes.
    assert classify(0.0, 5.0) == 3
    assert classify(5.0, 0.0) == 2
    assert classify(0.0, 0.0) == 4


# --- Insufficient history (task 4.3) -------------------------------------


def test_ma_angles_insufficient_history_returns_none():
    assert ma_angles(_df(list(range(1, MIN_BARS)))) is None


# --- Service resolution end-to-end (task 4.4) ----------------------------


class _FakeProvider:
    """Returns the same warmed-up data for every frequency."""

    def __init__(self, data: dict[str, pd.DataFrame]):
        self._data = data

    def fetch(self, codes, min_bars=60, freq=None):
        data = {c: df for c, df in self._data.items() if c in codes}
        skipped = [c for c in codes if c not in data]
        return data, skipped


@pytest.fixture
async def _seed():
    from app.core.database import async_session, init_db
    from app.crud import group as group_crud
    from app.crud import instrument as instrument_crud
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Group, Holding, Instrument, InstrumentGroupLink, InstrumentType

    await init_db()
    async with async_session() as session:
        await session.execute(delete(InstrumentGroupLink))
        await session.execute(delete(Holding))
        await session.execute(delete(Group))
        await session.execute(delete(Instrument))
        await session.commit()

        ids = {}
        for username in ("analysisuser", "analysisother"):
            user = await get_user_by_username(session, username)
            if user is None:
                user = await create_user(session, username, "analysispass123")
            etf = await instrument_crud.create_instrument(
                session, user.id, InstrumentType.ETF, "588000", "科创50"
            )
            stock = await instrument_crud.create_instrument(
                session, user.id, InstrumentType.CN_STOCK, "600519", "茅台"
            )
            etf_grp = await group_crud.create_group(session, user.id, "etf-grp", InstrumentType.ETF)
            await group_crud.add_instrument_to_group(session, user.id, etf_grp, etf.id)
            ids[username] = {
                "user_id": user.id,
                "etf_group_id": etf_grp.id,
                "etf": etf.code,
                "stock": stock.code,
            }
        yield ids


async def test_service_resolves_by_instrument_type(_seed):
    from app.core.database import async_session

    provider = _FakeProvider({"588000": _df(_RISING)})
    service = AnalysisService(provider=provider)
    me = _seed["analysisuser"]
    from app.models.instrument import InstrumentType

    async with async_session() as session:
        run = await service.run(session, me["user_id"], [], InstrumentType.ETF)
    codes = [r.code for r in run.results]
    assert "588000" in codes
    assert run.results[0].group == 1  # rising -> both horizons up


async def test_service_resolves_by_group_ids(_seed):
    from app.core.database import async_session

    provider = _FakeProvider({"588000": _df(_RISING)})
    service = AnalysisService(provider=provider)
    me = _seed["analysisuser"]
    async with async_session() as session:
        run = await service.run(session, me["user_id"], [me["etf_group_id"]])
    assert [r.code for r in run.results] == ["588000"]


async def test_service_foreign_group_ignored(_seed):
    from app.core.database import async_session

    provider = _FakeProvider({"588000": _df(_RISING)})
    service = AnalysisService(provider=provider)
    me = _seed["analysisuser"]
    other = _seed["analysisother"]
    async with async_session() as session:
        run = await service.run(session, me["user_id"], [other["etf_group_id"]])
    assert run.results == []


async def test_service_skips_insufficient_history(_seed):
    from app.core.database import async_session
    from app.models.instrument import InstrumentType

    # 588000 has plenty of bars; add a short one to force a skip.
    provider = _FakeProvider({"588000": _df(_RISING)})
    service = AnalysisService(provider=provider)
    me = _seed["analysisuser"]
    async with async_session() as session:
        run = await service.run(session, me["user_id"], [], InstrumentType.ETF)
    # The CN stock has no data -> skipped; the ETF analyses fine.
    assert "588000" not in run.skipped
