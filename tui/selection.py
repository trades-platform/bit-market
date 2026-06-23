"""Watch-list selection logic.

The user interactively chooses *what* to monitor: either their holdings of a
given supported type (ETF or A-share stock) or one of their groups. Selection
resolution always filters to :data:`tui.models.SUPPORTED_TYPES`; unsupported
instruments (HK/US stocks, futures) are dropped rather than displayed.

Web codes (e.g. ``510300``) are used everywhere for display. The real code used
for tickflow realtime subscription is derived only at subscription time via
:func:`real_code`.
"""

from __future__ import annotations

from dataclasses import dataclass

from core_data.resolver import symbol_resolver

from tui.models import SUPPORTED_TYPES, Group, Instrument


@dataclass(frozen=True)
class WatchItem:
    """A single monitored symbol, identified by its web code."""

    code: str
    name: str
    type: str


def supported_items(instruments: list[Instrument]) -> list[WatchItem]:
    """Project instruments to watch items, dropping unsupported types.

    Order is preserved and duplicate web codes are removed (first wins).
    """
    seen: set[str] = set()
    items: list[WatchItem] = []
    for inst in instruments:
        if inst.type not in SUPPORTED_TYPES:
            continue
        if inst.code in seen:
            continue
        seen.add(inst.code)
        items.append(WatchItem(code=inst.code, name=inst.name, type=inst.type))
    return items


def holdings_of_type(holdings: list[Instrument], type_: str) -> list[WatchItem]:
    """Return supported holdings narrowed to a single instrument type."""
    return supported_items([h for h in holdings if h.type == type_])


def sort_items_by_value(
    items: list[WatchItem],
    values: dict[str, float],
    desc: bool,
) -> list[WatchItem]:
    """Stable-order ``items`` by a per-code numeric value.

    Used to sort the watch table by a computed column (e.g. Chg% or Dev%).
    Codes without a value yet (still loading) always sink to the bottom
    regardless of direction, so half-populated tables don't surface blanks at
    the top. Input order is otherwise preserved (Python's sort is stable), so
    ties keep their original position.
    """
    present: list[tuple[WatchItem, float]] = []
    missing: list[WatchItem] = []
    for it in items:
        value = values.get(it.code)
        if value is None:
            missing.append(it)
        else:
            present.append((it, value))
    present.sort(key=lambda iv: iv[1], reverse=desc)
    return [it for it, _ in present] + missing


def sort_items_by_momentum(
    items: list[WatchItem],
    keys: dict[str, tuple[int, float]],
    desc: bool,
) -> list[WatchItem]:
    """Stable-order ``items`` by a per-code momentum sort key.

    Each key is ``(action_rank, neg_abs_score)``: action_rank 0 = 转多, 1 = 走弱,
    2 = other (持续*/震荡). Sorting ascending by this key surfaces actionable
    badges (转多/走弱) first, then by |composite| within a rank. ``desc`` flips the
    whole order (the useful, actionable-first order is the first/descending
    click). Codes without a key yet sink to the bottom regardless of direction.
    """
    present: list[tuple[WatchItem, tuple[int, float]]] = []
    missing: list[WatchItem] = []
    for it in items:
        key = keys.get(it.code)
        if key is None:
            missing.append(it)
        else:
            present.append((it, key))
    present.sort(key=lambda iv: iv[1], reverse=not desc)
    return [it for it, _ in present] + missing


def real_code(web_code: str, market: str | None = None) -> str:
    """Resolve a display (web) code to the real code used for subscription."""
    real, _domain = symbol_resolver.resolve(web_code, market)
    return real


def tickflow_symbol(web_code: str) -> str:
    """Return the exchange-suffixed symbol tickflow's realtime stream expects.

    The realtime websocket only delivers quotes for symbols carrying an exchange
    suffix (``.SH``/``.SZ``); bare codes are silently accepted but never pushed,
    and pushed quotes echo the suffixed form. The exchange is inferred from the
    leading digit of the A-share/ETF code:

    * ``5``/``6``/``9`` -> Shanghai (``.SH``)
    * ``0``/``1``/``2``/``3`` -> Shenzhen (``.SZ``)
    * ``4``/``8`` -> Beijing (``.BJ``)
    """
    code = web_code.strip().upper()
    if "." in code:
        return code
    head = code[:1]
    if head in {"5", "6", "9"}:
        suffix = "SH"
    elif head in {"0", "1", "2", "3"}:
        suffix = "SZ"
    elif head in {"4", "8"}:
        suffix = "BJ"
    else:
        suffix = "SH"
    return f"{code}.{suffix}"


def supported_group_types(groups: list[Group]) -> list[Group]:
    """Filter groups to those whose type the TUI can monitor."""
    return [g for g in groups if g.type in SUPPORTED_TYPES]
