"""Shared market-domain constants.

A-share 板块 (sector) domains are served only by TDX and are not part of the
default core-data routing chain, so callers (the market + screening APIs) must
pin ``source="tdx"`` for them. Centralised here so the market-data endpoint and
the screening pipeline agree on the exact set.
"""

from __future__ import annotations

#: A-share 板块 domains routed to the ``tdx`` backend.
SECTOR_DOMAINS: frozenset[str] = frozenset(
    {
        "cn_industry",
        "cn_concept",
        "cn_strategy",
        "cn_sw_l1",
        "cn_sw_l2",
        "cn_sw_l3",
    }
)

#: Equity domains. ``cn_stock`` uses the default backend; HK/US route through
#: the free-backend chain. ETF constituent screens hint these per market.
EQUITY_DOMAINS: frozenset[str] = frozenset({"cn_stock", "hk_stock", "us_stock"})

#: Markets accepted as a ``market`` routing hint for ad-hoc screen codes.
SCREEN_MARKETS: frozenset[str] = SECTOR_DOMAINS | EQUITY_DOMAINS
