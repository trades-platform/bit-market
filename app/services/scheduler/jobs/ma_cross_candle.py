"""Built-in job: a counter-trend candle after a moving-average cross.

Watches the latest bar of the row's ``frequency`` for the candle that runs
against the cross state it sits in: a bullish bar while SMA(fast) is below
SMA(slow) (``dead_bullish``, a rebound inside a decline) or a bearish bar while it
is at or above (``golden_bearish``, a pullback inside a rise).

``core-ti``'s ``ma_cross`` is a *state*, so the bar's position after the cross is
the length of the trailing same-state run (1 = the cross bar itself). The cross
must actually be *observed* -- the bar just before the run carries the opposite
state -- or the run may be a truncated tail (an old cached frame, a NaN gap) whose
real start is unknown, and the position would be a guess.

Everything is derived from the bars fetched on this run: no state is read or
written, so the same frame and params always give the same verdict. ``repeat=first``
only suppresses later counter candles *within the window of one run's frame*; it
is not a cross-run de-duplication, so an unchanged bar matches on every run.

``pct_change`` / ``lookback_pct`` are presentation only: they are computed for a
matched instrument and never decide whether it matched.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd
import structlog
from core_data import Frequency

from app.models.instrument import InstrumentType
from app.services.analysis.ma_cross_streak import cross_state_streak
from app.services.indicators import get_engine, indicator_column
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs._params import check_email_params
from app.services.scheduler.jobs.choices import SCOPE_TYPE_OPTIONS
from app.services.scheduler.registry import HitField, ParamField, ParamOption, job_registry
from app.services.scheduler.universe import UniverseMember, resolve_universe

logger = structlog.get_logger(__name__)

JOB_NAME = "ma_cross_candle"

_PATTERN_OPTIONS = (
    ParamOption(value="dead_bullish", label="死叉后阳线"),
    ParamOption(value="golden_bearish", label="金叉后阴线"),
    ParamOption(value="any", label="叉后反向K线"),
)
_PATTERNS = tuple(o.value for o in _PATTERN_OPTIONS)
_REPEAT_OPTIONS = (
    ParamOption(value="first", label="仅窗口首根"),
    ParamOption(value="every", label="每根"),
)
_REPEATS = tuple(o.value for o in _REPEAT_OPTIONS)
_TYPES = tuple(t.value for t in InstrumentType)

#: Upper bound on every period / position / lookback, so the fetch depth stays
#: within what the provider can date back (at most 2001 bars).
_MAX_PERIOD = 1000
_MAX_INSTRUMENTS = 100
#: Bars of valid state kept beyond the slow average's warm-up.
_BARS_PAD = 60

#: Trading days per bar: 240 trading minutes a day, 5 days a week, 21 a month.
_DAYS_PER_BAR = {
    "1m": 1 / 240,
    "5m": 5 / 240,
    "15m": 15 / 240,
    "30m": 30 / 240,
    "60m": 60 / 240,
    "2h": 0.5,
    "1d": 1.0,
    "1w": 5.0,
    "1M": 21.0,
}

#: Which candle runs against each cross state, and the pattern it makes.
_COUNTER = {"dead": ("bullish", "dead_bullish"), "golden": ("bearish", "golden_bearish")}


def _bars_needed(slow: int, hi: int, lookback: int) -> int:
    """Bars to fetch: warm SMA(slow), then see ``hi + 1`` bars of state (the run
    plus the opposite bar before it) with at least the usual pad, and hold the
    lookback window plus the current bar."""
    return max(slow + max(_BARS_PAD, hi + 1), lookback + 1)


def _cross_days(bars: int, freq: str) -> float:
    """``bars`` of ``freq`` as approximate trading days, never below 0.01."""
    return float(max(0.01, round(bars * _DAYS_PER_BAR[freq], 2)))


# --- validation ---------------------------------------------------------------


def _strict_int(name: str, value: Any) -> int:
    """A real ``int`` -- never a bool, float, string or ``None``."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"`{name}` must be an integer (got {value!r})")  # noqa: TRY004 - the save path reports ValueError
    return value


def _enum(name: str, value: Any, allowed: tuple[str, ...], default: str) -> str:
    if value is None or value == "":
        return default
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"`{name}` must be one of {'/'.join(allowed)} (got {value!r})")
    return value


def _target_code(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"`code` must be a string (got {value!r})")  # noqa: TRY004 - the save path reports ValueError
    return value.strip() or None


def _group(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"`group_id` must be a positive integer (got {value!r})")
    return value


def _scope(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or value not in _TYPES:
        raise ValueError(f"`scope_type` must be one of {'/'.join(_TYPES)} (got {value!r})")
    return value


def _codes(value: Any) -> list[dict[str, str]] | None:
    """``codes`` as ``{type, code}`` dicts, ``None`` when unset."""
    if value is None or (isinstance(value, list) and not value):
        return None
    if not isinstance(value, list):
        raise ValueError(  # noqa: TRY004 - the save path reports ValueError
            f"`codes` must be a list of {{type, code}} entries (got {value!r})"
        )
    if len(value) > _MAX_INSTRUMENTS:
        raise ValueError(f"`codes` lists {len(value)} instruments; at most {_MAX_INSTRUMENTS}")
    out: list[dict[str, str]] = []
    for i, item in enumerate(value):
        if isinstance(item, dict) and set(item) == {"type", "code"}:
            type_value, code = item["type"], item["code"]
        elif isinstance(item, list | tuple) and len(item) == 2:
            type_value, code = item
        else:
            raise ValueError(f"`codes[{i}]` must be {{type, code}} or [type, code] (got {item!r})")
        if not isinstance(type_value, str) or type_value not in _TYPES:
            raise ValueError(f"`codes[{i}]` type must be one of {'/'.join(_TYPES)} (got {type_value!r})")
        if not isinstance(code, str) or not code.strip():
            raise ValueError(f"`codes[{i}]` code must be a non-empty string (got {code!r})")
        out.append({"type": type_value, "code": code.strip()})
    return out


def validate(
    *,
    code: str | None = None,
    frequency: str,
    pattern: str = "dead_bullish",
    fast: int = 20,
    slow: int = 60,
    hit_range: list[int] | tuple[int, int] = (2, 20),
    repeat: str = "first",
    lookback: int = 5,
    group_id: int | None = None,
    scope_type: str | None = None,
    codes: list[Any] | None = None,
    email_config: str | None = None,
    email_to: list[str] | str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Check and normalise the params -- the one parser behind save and run.

    ``**extra`` is the run-time twin of the save path's unknown-key check: a key
    written straight into the database fails the run instead of being ignored.
    """
    freq = Frequency(frequency).value
    if extra:
        raise ValueError(f"unknown params for {JOB_NAME}: {', '.join(sorted(extra))}")

    watched = _enum("pattern", pattern, _PATTERNS, "dead_bullish")
    repeat_mode = _enum("repeat", repeat, _REPEATS, "first")

    fast_period = _strict_int("fast", fast)
    slow_period = _strict_int("slow", slow)
    if not 1 <= fast_period < slow_period <= _MAX_PERIOD:
        raise ValueError(
            f"`fast`/`slow` must satisfy 1 <= fast < slow <= {_MAX_PERIOD} (got fast={fast_period}, slow={slow_period})"
        )

    if not isinstance(hit_range, list | tuple) or len(hit_range) != 2:
        raise ValueError(f"`hit_range` must be a [lo, hi] pair (got {hit_range!r})")
    lo = _strict_int("hit_range[0]", hit_range[0])
    hi = _strict_int("hit_range[1]", hit_range[1])
    if not 1 <= lo <= hi <= _MAX_PERIOD:
        raise ValueError(f"`hit_range` must satisfy 1 <= lo <= hi <= {_MAX_PERIOD} (got [{lo}, {hi}])")

    window = _strict_int("lookback", lookback)
    if not 1 <= window <= _MAX_PERIOD:
        raise ValueError(f"`lookback` must satisfy 1 <= lookback <= {_MAX_PERIOD} (got {window})")

    single = _target_code(code)
    group = _group(group_id)
    scope = _scope(scope_type)
    listed = _codes(codes)
    kinds = (single is not None) + (listed is not None) + (group is not None or scope is not None)
    if kinds == 0:
        raise ValueError(f"{JOB_NAME} requires a `code`, a `codes` list or a group/scope target")
    if kinds > 1:
        raise ValueError(f"{JOB_NAME} takes exactly one target: a `code`, a `codes` list, or a group and/or scope")

    check_email_params(email_config, email_to)

    if single is not None:
        target: dict[str, Any] = {"code": single}
    elif listed is not None:
        target = {"codes": listed}
    else:
        target = {"group_id": group, "scope_type": scope}

    return {
        "freq": freq,
        "pattern": watched,
        "fast": fast_period,
        "slow": slow_period,
        "lo": lo,
        "hi": hi,
        "repeat": repeat_mode,
        "lookback": window,
        "bars": _bars_needed(slow_period, hi, window),
        "target": target,
    }


# --- evaluation (pure) --------------------------------------------------------


def _number(value: Any) -> float | None:
    """A cell as a finite float, ``None`` when it is not one."""
    try:
        number = float(pd.to_numeric(value, errors="coerce"))
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _column(frame: pd.DataFrame, name: str) -> pd.Series | None:
    """One column as a Series; ``None`` when absent or duplicated (a 2-D slice)."""
    if name not in frame.columns:
        return None
    column = frame[name]
    return column if isinstance(column, pd.Series) else None


def _candle(frame: pd.DataFrame | None, index: int) -> str | None:
    """``bullish`` / ``bearish`` / ``flat`` for one bar, ``None`` when unreadable."""
    if frame is None or frame.empty:
        return None
    opens, closes = _column(frame, "open"), _column(frame, "close")
    if opens is None or closes is None or not -len(frame) <= index < len(frame):
        return None
    open_, close = _number(opens.iloc[index]), _number(closes.iloc[index])
    if open_ is None or close is None:
        return None
    if close > open_:
        return "bullish"
    if close < open_:
        return "bearish"
    return "flat"


def _pct(curr: float, ref: float) -> float | None:
    """``(curr - ref) / ref`` in percent, rounded; ``None`` when it overflows."""
    raw = (float(curr) - float(ref)) / float(ref) * 100.0
    if not math.isfinite(raw):
        return None
    rounded = round(raw, 2)
    return 0.0 if rounded == 0 else rounded


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _pct_change(close: pd.Series) -> float | None:
    """The latest bar's change against the previous close."""
    if len(close) < 2:
        return None
    curr, prev = _finite(close.iloc[-1]), _finite(close.iloc[-2])
    if curr is None or prev is None or prev <= 0:
        return None
    return _pct(curr, prev)


def _lookback_pct(close: pd.Series, lookback: int, hit_pattern: str) -> float | None:
    """The latest close against the extreme of the previous ``lookback`` closes.

    ``dead_bullish`` measures from the lowest close (how far it rebounded),
    ``golden_bearish`` from the highest (how far it pulled back). Bad closes in
    the window are skipped; a history shorter than the window is ``None`` rather
    than a figure labelled with a window it does not cover.
    """
    if len(close) < lookback + 1:
        return None
    curr = _finite(close.iloc[-1])
    if curr is None:
        return None
    window = close.iloc[-1 - lookback : -1]
    valid = [float(v) for v in window if np.isfinite(v) and v > 0]
    if not valid:
        return None
    ref = min(valid) if hit_pattern == "dead_bullish" else max(valid)
    return _pct(curr, ref)


def _verdict(
    cross: str | None = None,
    cross_bars: int = 0,
    cross_observed: bool = False,
    candle: str | None = None,
    matched: bool = False,
) -> dict[str, Any]:
    return {
        "cross": cross,
        "cross_bars": cross_bars,
        "cross_observed": cross_observed,
        "candle": candle,
        "matched": matched,
    }


def _evaluate(
    frame: pd.DataFrame | None,
    *,
    fast: int,
    slow: int,
    lo: int,
    hi: int,
    pattern: str,
    repeat: str,
    lookback: int,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """``(verdict, detail)`` for one frame; ``detail`` only when it matched.

    The verdict is always complete (it is the single-code run's ``last_state``);
    ``detail`` carries the matched bar's values for the hit.
    """
    raw_close = None if frame is None or frame.empty else _column(frame, "close")
    if raw_close is None:
        return _verdict(), None

    candle = _candle(frame, -1)
    work = frame.loc[:, ~frame.columns.duplicated()].copy()
    if raw_close.dtype == object:
        # Cell by cell: a huge int in an object column overflows the vectorised cast.
        close = raw_close.map(_number).astype(float)
    else:
        close = pd.to_numeric(raw_close, errors="coerce").astype(float)
    work["close"] = close.where(np.isfinite(close))

    get_engine().ma_cross(work, fast=fast, slow=slow)
    ma_fast = pd.to_numeric(work[indicator_column("sma", period=fast)], errors="coerce").astype(float)
    ma_slow = pd.to_numeric(work[indicator_column("sma", period=slow)], errors="coerce").astype(float)
    state = pd.to_numeric(work[indicator_column("ma_cross", fast=fast, slow=slow)], errors="coerce").astype(float)
    state = state.where(np.isfinite(ma_fast) & np.isfinite(ma_slow))

    signed = cross_state_streak(state)
    if signed is None:
        return _verdict(candle=candle), None

    last = int(state.iloc[-1])
    cross = "golden" if last > 0 else "dead"
    n = abs(int(signed))
    observed = bool(n < len(state) and pd.notna(state.iloc[-n - 1]) and int(state.iloc[-n - 1]) == -last)
    if not observed:
        return _verdict(cross=cross, candle=candle), None

    wanted, hit_pattern = _COUNTER[cross]
    matched = lo <= n <= hi and pattern in ("any", hit_pattern) and candle == wanted
    if matched and repeat == "first":
        # Position k of the run (1 = the cross bar) sits at index k - n - 1.
        matched = not any(_candle(frame, k - n - 1) == wanted for k in range(lo, n))
    verdict = _verdict(cross=cross, cross_bars=n, cross_observed=True, candle=candle, matched=matched)
    if not matched:
        return verdict, None

    raw_open = _column(frame, "open")  # a match implies a readable candle, so never None
    return verdict, {
        "pattern": hit_pattern,
        "cross_bars": n,
        "pct_change": _pct_change(work["close"]),
        "lookback_pct": _lookback_pct(work["close"], lookback, hit_pattern),
        "open": round(float(_number(raw_open.iloc[-1])), 4),
        "close": round(float(_number(raw_close.iloc[-1])), 4),
        "ma_fast": round(float(ma_fast.iloc[-1]), 4),
        "ma_slow": round(float(ma_slow.iloc[-1]), 4),
    }


def _hit(member: UniverseMember, checked: dict[str, Any], detail: dict[str, Any]) -> dict[str, Any]:
    """One matched instrument; ``market`` lets the feed open the chart on the
    domain the scan read, even for a board or a deleted instrument."""
    freq = checked["freq"]
    return {
        "code": member.code,
        "type": member.type,
        "name": member.name,
        "market": member.market,
        "frequency": freq,
        "fast": checked["fast"],
        "slow": checked["slow"],
        "lookback": checked["lookback"],
        "pattern": detail["pattern"],
        "cross_bars": detail["cross_bars"],
        "cross_days": _cross_days(detail["cross_bars"], freq),
        "pct_change": detail["pct_change"],
        "lookback_pct": detail["lookback_pct"],
        "open": detail["open"],
        "close": detail["close"],
        "ma_fast": detail["ma_fast"],
        "ma_slow": detail["ma_slow"],
    }


def _evaluate_checked(frame: pd.DataFrame | None, checked: dict[str, Any]):
    return _evaluate(
        frame,
        fast=checked["fast"],
        slow=checked["slow"],
        lo=checked["lo"],
        hi=checked["hi"],
        pattern=checked["pattern"],
        repeat=checked["repeat"],
        lookback=checked["lookback"],
    )


# --- registration and run -----------------------------------------------------


@job_registry.job(
    name=JOB_NAME,
    label="均线交叉反向K线",
    description=(
        "在所选周期上，快线处于死叉状态时提醒阳线（下跌中的反抽）、处于金叉状态时提醒阴线（上涨中的回踩）。"
        "只在交叉后第 [lo, hi] 根内、且交叉确实出现在取回的 K 线中时提醒；"
        "通知给出叉后根数与折算天数、当根涨跌幅和近若干根的极值涨跌幅（仅展示，不过滤）。"
    ),
    requires_code=False,
    supports_group=True,
    params=(
        ParamField(
            name="pattern",
            label="形态",
            type="enum",
            required=True,
            default="dead_bullish",
            options=_PATTERN_OPTIONS,
            help=(
                "死叉后阳线=快线在慢线下方时的阳线；金叉后阴线=快线在慢线上方(含相等)时的阴线；"
                "叉后反向K线=二者任一。改回“请选择”即回退默认（死叉后阳线）。"
            ),
        ),
        ParamField(
            name="fast",
            label="快线周期",
            type="int",
            required=True,
            default=20,
            help="较短的 SMA 周期，1~999 且必须小于慢线周期。整数输入会被截断为整数。",
        ),
        ParamField(
            name="slow",
            label="慢线周期",
            type="int",
            required=True,
            default=60,
            help="较长的 SMA 周期，最大 1000。整数输入会被截断为整数。",
        ),
        ParamField(
            name="hit_range",
            label="叉后位置 [lo, hi]",
            type="int_pair",
            required=True,
            default=(2, 20),
            help=(
                "反向 K 线位于交叉后第 lo~hi 根时才提醒，1 = 交叉当根，1 <= lo <= hi <= 1000。"
                "默认 [2, 20]（API 创建且省略时编辑页两格为空）。"
            ),
        ),
        ParamField(
            name="repeat",
            label="重复提醒",
            type="enum",
            required=True,
            default="first",
            options=_REPEAT_OPTIONS,
            help=(
                "仅窗口首根=窗口内只提醒第一根反向 K 线（十字星与坏数据不抑制），不是跨运行去重；"
                "每根=窗口内每根反向 K 线都提醒。改回“请选择”即回退默认（仅窗口首根）。"
            ),
        ),
        ParamField(
            name="lookback",
            label="回看极值根数",
            type="int",
            required=True,
            default=5,
            help=(
                "按前 N 根收盘价计算到当前收盘的对称极值涨跌幅：死叉后阳线取距最低收盘的最大涨幅，"
                "金叉后阴线取距最高收盘的最大跌幅。范围 1~1000，仅用于通知展示、不过滤命中；"
                "整数输入会被浏览器截断小数；>= 300 时取数深度超过 300 根。"
            ),
        ),
        ParamField(
            name="group_id",
            label="分组 ID",
            type="int",
            help="监控某个自选分组的全部成员；与单个代码二选一。",
        ),
        ParamField(
            name="scope_type",
            label="标的类型",
            type="enum",
            options=SCOPE_TYPE_OPTIONS,
            help="监控某一类标的（可与分组组合取交集）；留空表示不按类型过滤。",
        ),
    ),
    hit_fields=(
        HitField(key="pattern", label="形态"),
        HitField(
            key="cross_bars",
            label="叉后位置",
            template="第{cross_bars}根{frequency} ({cross_days}天)",
        ),
        HitField(key="pct_change", label="当根涨跌"),
        HitField(key="lookback_pct", label="区间涨跌", template="近{lookback}根 {lookback_pct}"),
        HitField(key="close", label="开/收", template="{open} → {close}"),
        HitField(key="ma_fast", label="快线", template="MA{fast} {ma_fast}"),
        HitField(key="ma_slow", label="慢线", template="MA{slow} {ma_slow}"),
    ),
    name_template="MA{fast}/{slow}{pattern}",
    validate_params=validate,
)
async def ma_cross_candle(
    ctx: JobContext,
    _state: dict[str, Any] | None,
    *,
    code: str | None = None,
    frequency: str,
    **params: Any,
) -> dict[str, Any]:
    checked = validate(code=code, frequency=frequency, **params)
    freq, bars, target = checked["freq"], checked["bars"], checked["target"]

    if "code" in target:
        (member,) = await resolve_universe(ctx.db, code=target["code"])
        frame = await ctx.kline.fetch(member.code, freq, bars=bars, market=member.market)
        verdict, detail = _evaluate_checked(frame, checked)
        payload = _hit(member, checked, detail) if detail is not None else None
        return {"state": verdict, "payload": payload}

    universe = await resolve_universe(ctx.db, **target)
    buckets: dict[str | None, list[UniverseMember]] = {}
    for member in universe:
        buckets.setdefault(member.market, []).append(member)

    frames: dict[tuple[str, str | None], pd.DataFrame | None] = {}
    for market, members in buckets.items():
        codes = list(dict.fromkeys(m.code for m in members))
        try:
            got = await ctx.kline.fetch_many(codes, freq, bars=bars, markets=dict.fromkeys(codes, market))
        except Exception as exc:  # noqa: BLE001 - one market's failure must not sink the others
            logger.warning(
                "ma_cross_candle.fetch_failed",
                market=market,
                frequency=freq,
                count=len(codes),
                error=f"{type(exc).__name__}: {exc}",
            )
            continue
        for c in codes:
            frames[(c, market)] = got.get(c)

    hits: list[dict[str, Any]] = []
    for member in universe:
        key = (member.code, member.market)
        if key not in frames:
            continue
        try:
            _, detail = _evaluate_checked(frames[key], checked)
            if detail is not None:
                hits.append(_hit(member, checked, detail))
        except Exception as exc:  # noqa: BLE001 - one bad instrument must not sink the scan
            logger.warning(
                "ma_cross_candle.evaluate_failed",
                code=member.code,
                market=member.market,
                error=f"{type(exc).__name__}: {exc}",
            )

    payload = {"matched": hits, "scanned": len(universe), "matched_count": len(hits)} if hits else None
    return {"state": {"scanned": len(universe), "matched_count": len(hits)}, "payload": payload}
