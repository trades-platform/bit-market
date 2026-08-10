"""Which backend domain serves an instrument's klines.

`MarketDataProvider.fetch` takes a ``markets`` mapping that decides the backend
per code: ``cn_future*`` goes to nanhua, 板块 domains go to tdx, ``hk_stock`` /
``us_stock`` pin no source so core-data routes them through its free-backend
chain, and everything else uses the default. A caller that omits the mapping
sends every code to the default backend, which does not serve futures, 板块 or
overseas listings and returns nothing -- silently, since a code with no data is
indistinguishable from one that simply did not match.

Centralised because the rule was previously inlined, futures-only, in the two
scan jobs that happened to need it, while the shared kline accessor had no
mapping at all.
"""

from __future__ import annotations

from app.models.instrument import InstrumentType
from app.services.futures import future_domain_for_code

#: Instrument types whose market domain is the type's own name. The provider
#: reads these as "do not pin a source", letting core-data route the code.
_SELF_NAMED_DOMAINS = frozenset(
    {InstrumentType.HK_STOCK.value, InstrumentType.US_STOCK.value}
)


def market_for(type_value: str, code: str, stored: str | None = None) -> str | None:
    """The market domain routing *code*, or ``None`` for the default backend.

    *stored* is the instrument's recorded ``market``, which wins when set. Only
    板块 boards have one: their domain (``cn_industry`` … ``cn_sw_l3``) cannot be
    worked out from a type and a code, so the sync records it. Everything else
    derives, because a stored copy of a derivable value only invites the two to
    disagree.

    ``None`` is not "no market": it is the answer for A-shares and ETFs, which
    the default backend serves, and the provider already treats an unmapped code
    that way. A 板块 board synced before the column existed also answers ``None``
    and routes as it did before -- degraded, not broken, and self-correcting on
    the next sync.
    """
    if stored:
        return stored
    if type_value == InstrumentType.FUTURES.value:
        return future_domain_for_code(code)
    if type_value in _SELF_NAMED_DOMAINS:
        return type_value
    return None
