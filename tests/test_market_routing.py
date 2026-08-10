"""Every instrument type has an answer for which backend serves its klines.

The rule used to be inlined in two scan jobs, for futures only, while the shared
kline accessor had none — so a futures or overseas universe went to the default
backend, came back empty, and was reported as "nothing matched".
"""

import pytest

from app.models.instrument import InstrumentType
from app.services.market_routing import market_for


@pytest.mark.parametrize(
    ("type_value", "code", "expected"),
    [
        (InstrumentType.FUTURES.value, "AU8888", "cn_future_index"),
        (InstrumentType.FUTURES.value, "AU9999", "cn_future_continuous"),
        (InstrumentType.FUTURES.value, "au2608", "cn_future_main"),
        (InstrumentType.HK_STOCK.value, "00700", "hk_stock"),
        (InstrumentType.US_STOCK.value, "AAPL", "us_stock"),
        (InstrumentType.CN_STOCK.value, "600000", None),
        (InstrumentType.ETF.value, "510300", None),
        # 板块's board domain lives on the synced group, not the instrument, so
        # it cannot be derived here; answering None leaves them as they are.
        (InstrumentType.SECTOR.value, "BK0475", None),
    ],
)
def test_market_for(type_value, code, expected):
    assert market_for(type_value, code) == expected


def test_every_instrument_type_is_answered():
    """A new instrument type must be considered here rather than silently
    inheriting the default backend, which is how futures went unserved."""
    for member in InstrumentType:
        market_for(member.value, "000001")  # must not raise


def test_an_uncatalogued_type_falls_back_to_the_default():
    """`resolve_universe` yields an empty type for a code that is not in the
    catalogue, and that must route rather than crash."""
    assert market_for("", "000001") is None


def test_a_stored_domain_wins():
    """板块 boards record a domain the type and code cannot express."""
    assert market_for(InstrumentType.SECTOR.value, "BK0475", "cn_sw_l1") == "cn_sw_l1"


def test_a_board_synced_before_the_column_still_routes():
    """Degraded, not broken: it routes as it did before and the next sync fills
    the domain in."""
    assert market_for(InstrumentType.SECTOR.value, "BK0475", None) is None


def test_the_sector_category_maps_agree():
    """Three lists name the same six 板块 categories: the tdx board types the
    sync fetches, the label->domain map it records, and the canonical domain set
    the provider routes by. A category added to one and not the others fails at
    sync time with a KeyError, or silently routes to the wrong backend."""
    from app.core.markets import SECTOR_DOMAINS
    from app.services.sector_sync import _BOARD_CATEGORIES, LABEL_TO_DOMAIN

    assert set(_BOARD_CATEGORIES.values()) == set(LABEL_TO_DOMAIN)
    assert set(LABEL_TO_DOMAIN.values()) == set(SECTOR_DOMAINS)
