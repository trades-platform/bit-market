"""Trend tool: the deterministic trend brief (scores, percentiles, rule labels) per instrument.

Namespace: ``trend``. ``get_trend_brief`` runs :func:`app.services.trend_insight.analyze_trends`
without a summarizer — the chat model narrates — on bars from the request-scoped
:class:`MarketDataCache`. Output size is budgeted by the number of instruments (§4.13).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from app.services.ai_insight.cache import MarketDataCache
from app.services.ai_insight.tools.base import (
    ToolContext,
    ToolError,
    ToolSpec,
    register,
)
from app.services.trend_insight import (
    FetchResult,
    Subject,
    TrendProfile,
    analyze_trends,
    clean_label,
    profile_names,
    resolve_profile,
    result_from_kline,
)
from app.services.trend_insight.app import TrendReport

_MAX_CODES = 10
_MIN_RECENT, _MAX_RECENT, _DEFAULT_RECENT = 1, 15, 5
#: (max instruments, detail, max recent rows) — the per-call output budget table.
_BUDGET: tuple[tuple[int, str, int], ...] = ((2, "full", 15), (5, "compact", 10), (_MAX_CODES, "labels", 0))
#: Hard ceiling on the serialized output (characters as a token proxy; ~3k tokens).
MAX_OUTPUT_CHARS = 8000
#: Market codes: letters/digits (any script), ``.``, ``_``, ``-``, ``:``; at most 32 characters.
_CODE = re.compile(r"[\w.\-:]{1,32}")
_MAX_ERROR = 200
_ARGS = frozenset({"codes", "profile", "recent"})


def _clip(text: str | None, limit: int) -> str | None:
    if text is None or len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


class CacheBarsSource:
    """:class:`~app.services.trend_insight.BarsSource` over the request-scoped market-data cache."""

    def __init__(self, cache: MarketDataCache, freq: str) -> None:
        self._cache, self._freq = cache, freq

    async def fetch_many(self, subjects: Sequence[Subject], bars: int) -> Mapping[str, FetchResult]:
        got = await self._cache.get([s.code for s in subjects], self._freq, min_bars=bars)
        out: dict[str, FetchResult] = {}
        for s in subjects:
            try:
                out[s.code] = result_from_kline(got.get(s.code))
            except Exception as exc:  # noqa: BLE001 - one malformed frame never fails the batch
                out[s.code] = FetchResult("error", detail=f"{type(exc).__name__}: {exc}")
        return out


#: Default of every argument: tells "omitted" apart from an explicit ``null`` (rejected; the schema
#: types contain no null).
_OMIT: Any = object()
_MAX_ERROR_MSG = 300


def _codes(ctx: ToolContext, codes: Any) -> tuple[list[str], int]:
    """``(effective codes, owned codes left out)`` -- the one list both the code budget and the
    fetch use. Omitted or ``[]`` means the caller's own scope (first 10); an explicit list is
    checked against ``maxItems`` on its raw length, then de-duplicated in order."""
    if codes is _OMIT or codes == []:
        if not ctx.owned:
            raise ToolError("no instruments in scope")
        owned = list(dict.fromkeys(ctx.owned))
        return owned[:_MAX_CODES], max(0, len(owned) - _MAX_CODES)
    if codes is None:
        raise ToolError("`codes` must not be null; omit it for your own instruments")
    if not isinstance(codes, list):
        raise ToolError("`codes` must be a list of instrument codes")
    if len(codes) > _MAX_CODES:
        raise ToolError(f"at most {_MAX_CODES} codes per call; split the request")
    for c in codes:
        if not isinstance(c, str) or not _CODE.fullmatch(c):
            raise ToolError(
                "each code must be a string of 1-32 letters, digits, '.', '_', '-' or ':'"
            )
    return list(dict.fromkeys(codes)), 0


def _count_codes(ctx: ToolContext, args: dict[str, Any]) -> int:
    """Instruments the call reads: the same effective list as the executor, after the executor's
    whole argument check (0 when any argument is invalid -- the executor then rejects the call
    before any fetch, so a bad call neither spends the code budget nor trips its cap)."""
    if not isinstance(args, Mapping):
        return 0
    extra = {k: v for k, v in args.items() if k not in _ARGS}
    try:
        wanted = _checked(ctx, args.get("codes", _OMIT), args.get("profile", _OMIT),
                          args.get("recent", _OMIT), extra)[0]
    except ToolError:
        return 0
    return len(wanted)


def _profile(value: Any) -> TrendProfile:
    if value is _OMIT:
        return resolve_profile(None)
    if not isinstance(value, str) or value not in profile_names():
        raise ToolError(f"invalid `profile`; allowed: {', '.join(profile_names())}")
    return resolve_profile(value)


def _recent(value: Any) -> int:
    if value is _OMIT:
        return _DEFAULT_RECENT
    if isinstance(value, bool) or not isinstance(value, int) or not _MIN_RECENT <= value <= _MAX_RECENT:
        raise ToolError(f"`recent` must be an integer between {_MIN_RECENT} and {_MAX_RECENT}")
    return value


def _budget(k: int, recent: int) -> tuple[str, int]:
    for cap, detail, rows in _BUDGET:
        if k <= cap:
            return detail, min(recent, rows)
    return "labels", 0


def _render(
    profile: str, detail: str, rows: int, truncated: bool, omitted: int, reports: list[TrendReport]
) -> dict[str, Any]:
    results = {}
    for r in reports:
        item = r.to_jsonable(detail, rows)
        item["name"] = clean_label(item["name"])
        item["error"] = _clip(item["error"], _MAX_ERROR)
        results[r.subject.code] = item
    out: dict[str, Any] = {
        "profile": profile,
        "detail": detail,
        "recent": rows,
        "truncated": truncated,
        "results": results,
    }
    if omitted:
        out["omitted_codes"] = omitted
    return out


def _size(out: dict[str, Any]) -> int:
    return len(json.dumps(out, ensure_ascii=False))


async def _get_trend_brief(
    ctx: ToolContext, codes: Any = _OMIT, profile: Any = _OMIT, recent: Any = _OMIT, **extra: Any
) -> dict[str, Any]:
    """Every final response is bounded: a result fits :data:`MAX_OUTPUT_CHARS`, an error message
    :data:`_MAX_ERROR_MSG` (fixed texts; arguments are never echoed)."""
    try:
        return await _brief(ctx, codes, profile, recent, extra)
    except ToolError as exc:
        raise ToolError(_clip(str(exc), _MAX_ERROR_MSG)) from None


def _checked(
    ctx: ToolContext, codes: Any, profile: Any, recent: Any, extra: Mapping[str, Any]
) -> tuple[list[str], int, TrendProfile, int]:
    """Every argument check of a call, shared by the executor and :func:`_count_codes`:
    ``(effective codes, owned codes left out, profile, recent)``; raises :class:`ToolError`."""
    if extra:
        raise ToolError(f"unknown argument(s); allowed: {', '.join(sorted(_ARGS))}")
    wanted, omitted = _codes(ctx, codes)
    prof = _profile(profile)
    asked = _recent(recent)
    if prof.freq is None:
        raise ToolError("the profile has no bar period")
    return wanted, omitted, prof, asked


async def _brief(ctx: ToolContext, codes: Any, profile: Any, recent: Any, extra: dict) -> dict[str, Any]:
    wanted, omitted, prof, asked = _checked(ctx, codes, profile, recent, extra)
    subjects = [Subject(c, clean_label(ctx.owned.get(c, ""))) for c in wanted]
    reports = await analyze_trends(subjects, CacheBarsSource(ctx.cache, prof.freq), prof)

    detail, rows = _budget(len(reports), asked)
    # Over budget: drop confirm columns (full -> compact), then halve rows, then labels only.
    while True:
        truncated = bool(omitted) or detail != "full" or rows < asked
        out = _render(prof.name, detail, rows, truncated, omitted, reports)
        if _size(out) <= MAX_OUTPUT_CHARS:
            return out
        if detail == "labels":
            raise ToolError("trend brief too large even at labels detail; request fewer codes")
        if detail == "full":
            detail = "compact"
        elif rows > 1:
            rows //= 2
        else:
            detail, rows = "labels", 0


_DESCRIPTION = (
    "trend: deterministic trend brief per instrument on daily bars — log-slope 20/60, "
    "efficiency 20 and RSRS 20 scores, each with its percentile (0-100) against its own last "
    "250 bars, 5-bar change and same-sign streak, plus rule labels: direction (up / down / "
    "short_up_long_down / short_down_long_up / unknown), direction_changed (true only when "
    "the previous bar had a different known direction), regime_bars (bars the short slope has "
    "stayed on its current side — not a direction change), divergence and strength. The labels are deterministic rule conclusions: describe "
    "them as given and never re-judge the direction yourself; quote only numbers present in the "
    "result. Detail shrinks with the number of codes (1-2 full, 3-5 compact, 6-10 labels only); "
    "`truncated: true` means fewer codes per call would return more detail. Omit `codes` for "
    "your own instruments; never pass null."
)

register(
    ToolSpec(
        name="get_trend_brief",
        description=_DESCRIPTION,
        parameters={
            "type": "object",
            "properties": {
                "codes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": _MAX_CODES,
                    "description": "Instrument codes (at most 10); omit for the caller's own instruments.",
                },
                "profile": {
                    "type": "string",
                    "enum": list(profile_names()),
                    "description": "Scoring profile; usually omit.",
                },
                "recent": {
                    "type": "integer",
                    "minimum": _MIN_RECENT,
                    "maximum": _MAX_RECENT,
                    "description": "Upper bound on recent bars attached (default 5).",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
        executor=_get_trend_brief,
        count_codes=_count_codes,
    )
)
