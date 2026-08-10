"""Tests for the boll_band_touch scheduler job.

Frames are built so the last bars land at a chosen %B: a long flat lead-in gives
the band a known width, then the tail is placed relative to it.
"""

import math

import pandas as pd
import pytest
from sqlalchemy import delete

from app.core.config import get_settings
from app.crud import group as group_crud
from app.crud import instrument as instrument_crud
from app.crud.user import create_user
from app.models.instrument import Group, Instrument, InstrumentGroupLink, InstrumentType
from app.models.user import User
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs.boll_band_touch import (
    _bands,
    _evaluate_bar,
    boll_band_touch,
)

_PERIOD = 20
#: Long enough to clear the screener's daily 250-bar minimum, so the cross-check
#: test compares two implementations on the same frame rather than on nothing.
_LEAD_BARS = 260


def _frame(tail: list[float], *, lead: float = 100.0, spread: float = 1.0) -> pd.DataFrame:
    """Frame whose band is warmed by an oscillating lead, then follows *tail*.

    The lead alternates ``lead ± spread`` so the rolling std -- and therefore the
    band width -- is a stable, known quantity before the tail bars land.
    """
    closes = [lead + (spread if i % 2 else -spread) for i in range(_LEAD_BARS)]
    closes.extend(tail)
    return pd.DataFrame({"close": closes, "high": closes, "low": closes})


def _bands_of(frame: pd.DataFrame, index: int = -1, std: float = 2.0) -> tuple[float, float]:
    """The ``(lower, upper)`` band values a frame's bar *index* sits against.

    Delegates to the job's own band helper rather than reimplementing the maths,
    so a fixture can never be built against a different std convention than the
    code under test. The independent check that the maths is *right* lives in the
    screener cross-check test.
    """
    upper, _mid, lower = _bands(frame.copy(), _PERIOD, std)
    return float(lower.iloc[index]), float(upper.iloc[index])


def _at_percent_b(target: float) -> pd.DataFrame:
    """Frame whose final close sits at ``%B == target``.

    Built iteratively: place a provisional tail, read the band it produced, then
    rewrite the final close onto it. The final bar feeds back into the rolling
    stats, so this is repeated until it settles.
    """
    frame = _frame([100.0])
    for _ in range(40):
        low, up = _bands_of(frame)
        frame = _frame([low + target * (up - low)])
    return frame


def _at_percent_b_pair(prev_target: float, last_target: float) -> pd.DataFrame:
    """Frame whose final **two** closes sit at the given %B values.

    Both bars have to be placed up front: rewriting the second-to-last bar after
    the fact would shift the rolling window the last bar is measured against, so
    the last bar would silently drift off its target. The second-to-last bar is
    converged first (its own band does not depend on the bar after it), then the
    last one with it held fixed.
    """
    prev_price = 100.0
    for _ in range(40):
        low, up = _bands_of(_frame([prev_price, 100.0]), index=-2)
        prev_price = low + prev_target * (up - low)
    last_price = 100.0
    for _ in range(40):
        low, up = _bands_of(_frame([prev_price, last_price]))
        last_price = low + last_target * (up - low)
    return _frame([prev_price, last_price])


class _FakeKline:
    """Serves a preset frame per code; an unknown code yields no data."""

    def __init__(self, frames: dict[str, pd.DataFrame | None]) -> None:
        self._frames = frames
        #: The market each read was routed with, so a test can assert on routing.
        self.markets: list[str | None] = []

    async def fetch(self, code, freq, bars=300, market=None):
        self.markets.append(market)
        return self._frames.get(code)

    async def fetch_many(self, codes, freq, bars=300, markets=None):
        markets = markets or {}
        return {c: await self.fetch(c, freq, bars, markets.get(c)) for c in codes}


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(InstrumentGroupLink))
        await db.execute(delete(Instrument))
        await db.execute(delete(Group))
        await db.execute(delete(User))
        await db.commit()


def _ctx(db, frames: dict[str, pd.DataFrame | None]) -> JobContext:
    return JobContext(db=db, kline=_FakeKline(frames), settings=get_settings())


async def _run(frames: dict[str, pd.DataFrame | None], **params):
    from app.core.database import async_session

    async with async_session() as db:
        return await boll_band_touch(_ctx(db, frames), None, frequency="1d", **params)


async def _seed_group(db, members: list[str]) -> int:
    user = await create_user(db, "boll_touch_user", "pw12345678")
    group = await group_crud.create_group(db, user.id, "布林观察池", InstrumentType.CN_STOCK)
    for code in members:
        inst = await instrument_crud.create_instrument(
            db, user.id, InstrumentType.CN_STOCK, code, code
        )
        await group_crud.add_instrument_to_group(db, user.id, group, inst.id)
    return group.id


# --- band selection --------------------------------------------------------


async def test_upper_band_selected_matches_price_at_upper():
    result = await _run({"600000": _at_percent_b(1.0)}, code="600000", band="upper")
    payload = result["payload"]
    assert payload is not None
    assert payload["band"] == "upper"
    assert payload["code"] == "600000"


async def test_upper_band_selected_ignores_a_price_at_the_lower_band():
    result = await _run({"600000": _at_percent_b(0.0)}, code="600000", band="upper")
    assert result["payload"] is None


async def test_lower_band_selected_matches_price_at_lower():
    result = await _run({"600000": _at_percent_b(0.0)}, code="600000", band="lower")
    assert result["payload"]["band"] == "lower"


async def test_lower_band_selected_ignores_a_price_at_the_upper_band():
    result = await _run({"600000": _at_percent_b(1.0)}, code="600000", band="lower")
    assert result["payload"] is None


async def test_any_band_matches_either_edge_and_names_the_one_hit():
    upper = await _run({"600000": _at_percent_b(1.0)}, code="600000", band="any")
    lower = await _run({"600000": _at_percent_b(0.0)}, code="600000", band="any")
    assert upper["payload"]["band"] == "upper"
    assert lower["payload"]["band"] == "lower"


async def test_any_band_ignores_a_price_between_the_bands():
    result = await _run({"600000": _at_percent_b(0.5)}, code="600000", band="any")
    assert result["payload"] is None


async def test_any_band_reports_the_nearer_edge_when_both_match():
    # Asserted on _evaluate_bar -- the tie is resolved there, and hand-built band
    # series make %B exact instead of leaving it to float noise in a built frame.
    upper, lower = pd.Series([11.0]), pd.Series([9.0])

    # tolerance 0.5 makes both half-conditions true at the mid (%B == 0.5).
    mid_bar = pd.DataFrame({"close": [10.0], "high": [10.0], "low": [10.0]})
    touch = _evaluate_bar(mid_bar, -1, upper, lower, "any", "close", 0.5)
    assert touch is not None
    assert touch[0] == "upper"
    assert touch[2] == pytest.approx(0.5)

    # A bar whose extremes span both bands matches both edges at a small
    # tolerance too; the upper edge still wins, and its own price is reported.
    wide_bar = pd.DataFrame({"close": [10.0], "high": [11.5], "low": [8.5]})
    spanning = _evaluate_bar(wide_bar, -1, upper, lower, "any", "extreme", 0.05)
    assert spanning[0] == "upper"
    assert spanning[1] == 11.5  # the high, not the low


async def test_any_band_at_the_maximum_tolerance_reports_a_single_edge():
    result = await _run(
        {"600000": _at_percent_b(0.5)},
        code="600000",
        band="any",
        tolerance=0.5,
        repeat="every",
    )
    assert result["payload"]["band"] in {"upper", "lower"}


async def test_unknown_band_value_is_rejected():
    with pytest.raises(ValueError, match="band"):
        await _run({"600000": _at_percent_b(1.0)}, code="600000", band="middle")


# --- tolerance -------------------------------------------------------------


async def test_default_tolerance_is_a_literal_touch():
    at_band = await _run({"600000": _at_percent_b(1.0)}, code="600000", band="upper")
    just_inside = await _run({"600000": _at_percent_b(0.97)}, code="600000", band="upper")
    assert at_band["payload"] is not None
    assert just_inside["payload"] is None


async def test_pierced_band_reports_percent_b_outside_the_unit_range():
    result = await _run({"600000": _at_percent_b(-0.2)}, code="600000", band="lower")
    assert result["payload"]["percent_b"] < 0


async def test_tolerance_applies_symmetrically_to_both_bands():
    upper = await _run(
        {"600000": _at_percent_b(0.96)}, code="600000", band="upper", tolerance=0.05
    )
    lower = await _run(
        {"600000": _at_percent_b(0.04)}, code="600000", band="lower", tolerance=0.05
    )
    assert upper["payload"]["band"] == "upper"
    assert lower["payload"]["band"] == "lower"


async def test_tolerance_out_of_range_is_rejected():
    with pytest.raises(ValueError, match="tolerance"):
        await _run({"600000": _at_percent_b(1.0)}, code="600000", tolerance=-0.1)
    with pytest.raises(ValueError, match="tolerance"):
        await _run({"600000": _at_percent_b(1.0)}, code="600000", tolerance=0.6)


# --- price_ref -------------------------------------------------------------


def _wick_frame() -> pd.DataFrame:
    """Frame whose last bar's high pierces the upper band but whose close does not."""
    frame = _at_percent_b(0.5)
    low, up = _bands_of(frame)
    frame.loc[frame.index[-1], "high"] = up + 1.0
    frame.loc[frame.index[-1], "low"] = low - 1.0
    return frame


async def test_extreme_reference_catches_a_wick_the_close_misses():
    frame = _wick_frame()
    hit = await _run({"600000": frame}, code="600000", band="upper", price_ref="extreme")
    assert hit["payload"]["band"] == "upper"
    assert hit["payload"]["price"] > hit["payload"]["upper"]


async def test_close_reference_ignores_the_same_wick():
    result = await _run({"600000": _wick_frame()}, code="600000", band="upper")
    assert result["payload"] is None


async def test_any_band_with_extreme_compares_high_to_upper_and_low_to_lower():
    frame = _at_percent_b(0.5)
    # Only the low reaches its band, so the lower edge must be the one reported
    # even though `any` also evaluates the high against the upper band.
    low, _up = _bands_of(frame)
    frame.loc[frame.index[-1], "low"] = low - 1.0
    result = await _run({"600000": frame}, code="600000", band="any", price_ref="extreme")
    payload = result["payload"]
    assert payload["band"] == "lower"
    assert payload["price"] < payload["lower"]


# --- repeat ----------------------------------------------------------------


async def test_default_repeat_alerts_on_a_held_band():
    """The default is `every`: a band held from the previous bar still alerts."""
    frame = _at_percent_b_pair(1.0, 1.0)
    result = await _run({"600000": frame}, code="600000", band="upper")
    assert result["payload"] is not None


async def test_new_touch_alerts_on_the_first_bar_to_reach_the_band():
    frame = _at_percent_b_pair(0.5, 1.0)  # preceding bar mid-band, latest at the top
    result = await _run({"600000": frame}, code="600000", band="upper", repeat="new_touch")
    assert result["payload"] is not None


async def test_new_touch_stays_quiet_while_the_band_is_held():
    frame = _at_percent_b_pair(1.0, 1.0)  # both bars on the upper band
    result = await _run({"600000": frame}, code="600000", band="upper", repeat="new_touch")
    assert result["payload"] is None


async def test_every_mode_alerts_even_when_the_band_was_already_held():
    frame = _at_percent_b_pair(1.0, 1.0)
    result = await _run({"600000": frame}, code="600000", band="upper", repeat="every")
    assert result["payload"] is not None


async def test_flip_from_lower_to_upper_counts_as_a_new_touch():
    frame = _at_percent_b_pair(0.0, 1.0)  # was on the lower band, now on the upper
    result = await _run({"600000": frame}, code="600000", band="any", repeat="new_touch")
    assert result["payload"]["band"] == "upper"


async def test_repeated_runs_over_unchanged_data_agree():
    frames = {"600000": _at_percent_b(1.0)}
    first = await _run(frames, code="600000", band="upper")
    second = await _run(frames, code="600000", band="upper")
    assert first == second


# --- skips -----------------------------------------------------------------


async def test_insufficient_history_is_skipped():
    short = pd.DataFrame({"close": [100.0] * 5, "high": [100.0] * 5, "low": [100.0] * 5})
    result = await _run({"600000": short}, code="600000", band="upper")
    assert result["payload"] is None


async def test_collapsed_band_is_skipped():
    flat = [100.0] * _LEAD_BARS
    frame = pd.DataFrame({"close": flat, "high": flat, "low": flat})
    result = await _run({"600000": frame}, code="600000", band="upper")
    assert result["payload"] is None


async def test_one_unusable_member_does_not_abort_the_group_scan():
    from app.core.database import async_session

    async with async_session() as db:
        gid = await _seed_group(db, ["600000", "600519"])
        frames = {"600000": None, "600519": _at_percent_b(1.0)}
        result = await boll_band_touch(
            _ctx(db, frames), None, frequency="1d", band="upper", group_id=gid
        )

    payload = result["payload"]
    assert payload["matched_count"] == 1
    assert payload["matched"][0]["code"] == "600519"


# --- targeting -------------------------------------------------------------


async def test_single_code_emits_a_flat_payload():
    result = await _run({"600000": _at_percent_b(1.0)}, code="600000", band="upper")
    payload = result["payload"]
    assert "matched" not in payload  # flat, not the aggregated shape
    assert payload["code"] == "600000"
    assert result["state"] == {"matched": True}


async def test_group_aggregates_matches_with_counts():
    from app.core.database import async_session

    async with async_session() as db:
        gid = await _seed_group(db, ["600000", "600519", "000001"])
        frames = {
            "600000": _at_percent_b(1.0),
            "600519": _at_percent_b(1.2),
            "000001": _at_percent_b(0.5),  # mid-band, no touch
        }
        result = await boll_band_touch(
            _ctx(db, frames), None, frequency="1d", band="upper", group_id=gid
        )

    payload = result["payload"]
    assert payload["scanned"] == 3
    assert payload["matched_count"] == 2
    assert {h["code"] for h in payload["matched"]} == {"600000", "600519"}
    assert result["state"]["matched_count"] == 2


async def test_group_with_no_match_emits_no_payload():
    from app.core.database import async_session

    async with async_session() as db:
        gid = await _seed_group(db, ["600000"])
        result = await boll_band_touch(
            _ctx(db, {"600000": _at_percent_b(0.5)}),
            None,
            frequency="1d",
            band="upper",
            group_id=gid,
        )

    assert result["payload"] is None
    assert result["state"]["matched_count"] == 0


async def test_both_a_code_and_a_group_is_rejected():
    with pytest.raises(ValueError, match="not both"):
        await _run({"600000": _at_percent_b(1.0)}, code="600000", group_id=1)


async def test_no_target_at_all_is_rejected():
    with pytest.raises(ValueError, match="requires a `code`"):
        await _run({"600000": _at_percent_b(1.0)})


# --- payload / params ------------------------------------------------------


async def test_payload_carries_the_full_band_context():
    result = await _run({"600000": _at_percent_b(1.0)}, code="600000", band="upper")
    payload = result["payload"]
    assert set(payload) == {
        "code",
        "type",
        "name",
        "frequency",
        "band",
        "period",
        "std",
        "price",
        "percent_b",
        "upper",
        "mid",
        "lower",
    }
    assert payload["frequency"] == "1d"
    assert payload["lower"] < payload["mid"] < payload["upper"]


async def test_group_hits_carry_the_instrument_type():
    from app.core.database import async_session

    async with async_session() as db:
        gid = await _seed_group(db, ["600000"])
        result = await boll_band_touch(
            _ctx(db, {"600000": _at_percent_b(1.0)}),
            None,
            frequency="1d",
            band="upper",
            group_id=gid,
        )

    hit = result["payload"]["matched"][0]
    assert hit["type"] == InstrumentType.CN_STOCK.value
    # _seed_group names each instrument after its own code.
    assert hit["name"] == "600000"


async def test_single_code_hit_carries_the_catalogued_type():
    from app.core.database import async_session

    async with async_session() as db:
        await _seed_group(db, ["600000"])  # catalogues 600000 as cn_stock
        result = await boll_band_touch(
            _ctx(db, {"600000": _at_percent_b(1.0)}),
            None,
            frequency="1d",
            band="upper",
            code="600000",
        )

    assert result["payload"]["type"] == InstrumentType.CN_STOCK.value
    assert result["payload"]["name"] == "600000"


async def test_uncatalogued_code_still_produces_a_hit():
    # Nothing seeded: the code is not in the instruments table at all.
    result = await _run({"600000": _at_percent_b(1.0)}, code="600000", band="upper")
    assert result["payload"]["code"] == "600000"
    assert result["payload"]["type"] == ""  # unspecified, not a failure
    assert result["payload"]["name"] == ""


async def test_any_band_never_reports_any_as_the_matched_band():
    result = await _run({"600000": _at_percent_b(0.0)}, code="600000", band="any")
    assert result["payload"]["band"] in {"upper", "lower"}


async def test_custom_band_parameters_are_honoured():
    result = await _run(
        {"600000": _at_percent_b(1.0)}, code="600000", band="upper", period=20, std=2.5
    )
    # A 2.5-sigma band is wider, so a price placed on the 2.0-sigma upper band
    # sits inside it and must not alert.
    assert result["payload"] is None
    assert (
        await _run({"600000": _at_percent_b(1.0)}, code="600000", band="upper", std=2.0)
    )["payload"] is not None


async def test_invalid_period_is_rejected():
    with pytest.raises(ValueError, match="period"):
        await _run({"600000": _at_percent_b(1.0)}, code="600000", period=1)


async def test_invalid_std_is_rejected():
    with pytest.raises(ValueError, match="std"):
        await _run({"600000": _at_percent_b(1.0)}, code="600000", std=0)


async def test_unknown_price_ref_and_repeat_are_rejected():
    with pytest.raises(ValueError, match="price_ref"):
        await _run({"600000": _at_percent_b(1.0)}, code="600000", price_ref="open")
    with pytest.raises(ValueError, match="repeat"):
        await _run({"600000": _at_percent_b(1.0)}, code="600000", repeat="always")


# --- cross-check against the screener --------------------------------------


async def test_percent_b_matches_the_screener_for_the_same_frame():
    """The job and `boll_percent_b` must never disagree about band position."""
    from app.services.screening.screeners.boll_percent_b import (
        BollPercentBParams,
        BollPercentBScreener,
    )

    frame = _at_percent_b(1.0)
    job = await _run({"600000": frame}, code="600000", band="upper", repeat="every")
    screened = BollPercentBScreener().evaluate(
        frame, BollPercentBParams(period=_PERIOD, std=2.0)
    )

    assert screened is not None
    assert not math.isnan(screened.score)
    assert job["payload"]["percent_b"] == pytest.approx(screened.score, abs=1e-4)
    assert job["payload"]["upper"] == pytest.approx(screened.snapshot["upper"], abs=1e-4)
    assert job["payload"]["lower"] == pytest.approx(screened.snapshot["lower"], abs=1e-4)
