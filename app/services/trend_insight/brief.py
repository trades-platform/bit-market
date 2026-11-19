"""The deterministic brief of one (instrument, as-of bar): rounded latest values, recent rows, labels.

Every number in the brief is rounded once here (3 significant digits, percentiles as integers
0-100, closes to 5 significant digits) and rendered with :func:`~.frame.num_str`, so the prompt,
the JSON and the LLM number whitelist all agree byte for byte.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

import pandas as pd

from app.services.trend_insight.frame import FIELDS, TrendFrame, num_str, pct100, round_sig
from app.services.trend_insight.labels import (
    DIRECTION_CHANGE_TEXT,
    DIRECTION_TEXT,
    DIVERGENCE_TEXT,
    STRENGTH_TEXT,
    Labels,
)
from app.services.trend_insight.ports import Subject
from app.services.trend_insight.profile import TrendProfile

Detail = Literal["full", "compact", "labels"]
DETAILS: tuple[str, ...] = ("full", "compact", "labels")
_CLOSE_SIG = 5
# A sign is unary only after a non-identifier character: a CJK character counts as a boundary
# (``为-0.4`` is negative) while ``slope20-60`` is a range. A leading point (``.5``) is a number.
_TOKEN = re.compile(
    r"""
    (?<!\d)(?P<y>\d{4})[-/.年](?P<m>\d{1,2})[-/.月](?P<d>\d{1,2})(?!\d)日?
        (?:[ T]?(?P<hh>\d{1,2}):(?P<mi>\d{2})(?!\d))?
    | (?<!\d)(?P<ym_y>\d{4})年(?P<ym_m>\d{1,2})月(?!\d)
    | (?<!\d)(?P<md_m>\d{1,2})月(?P<md_d>\d{1,2})[日号]
    | (?<![\d:])(?P<th>\d{1,2}):(?P<tm>\d{2})(?![\d:])
    | (?P<num>(?P<sign>(?<![A-Za-z0-9_.%)\]])[-+]|负)?
        (?:(?P<int>\d{1,3}(?:,\d{3})+(?!\d)|\d+)(?:\.(?P<frac>\d+))?|(?<!\d)\.(?P<lead>\d+))
        (?:[eE](?P<exp>[-+]?\d+))?)
      (?P<pct>\s*%)?
    """,
    re.VERBOSE,
)
#: A number token longer than this (raw characters) or with a normalised |exponent| past
#: MAX_NUMBER_EXPONENT cannot be compared; it is ``unsupported``, never expanded.
MAX_NUMBER_CHARS = 80
MAX_NUMBER_EXPONENT = 400
_POSITIONAL_MAX = 40
_EXCERPT = 20
# Chinese numerals (the prompt asks for Arabic digits). Unsupported where they spell a value:
# ``百分之八十``, a decimal ``九点五``, ``…万/亿``, or an integer in a value context (a unit after it --
# 元/块/倍/%/点/分 -- or a value word before it: 价/收盘/斜率/分位/值…). A window count
# (``二十根``, ``二百五十日``) becomes an ordinary token checked against the brief. Single ``一``/``两``
# are words (一致、一直、上一根、两者), never numbers; so is ``十分``.
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
              "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_D = "".join(_CN_DIGITS)
_CN_RUN = re.compile(rf"(?P<pct>百分之)?(?P<n>[{_CN_D}十百千万亿]+(?:点[{_CN_D}]+)?)")
_CN_WINDOW = "根日天"
_CN_UNIT_AFTER = "元块倍%点分"
_CN_VALUE_BEFORE = re.compile(
    r"(?:价|收盘|开盘|最高|最低|斜率|分位|效率|RSRS|值|涨幅|跌幅|收益)"
    r"(?:为|是|约|在|报|达|处于|位于|仅|:)?\s*$"
)
# A full-width comma is a thousands separator only inside a valid 3-digit grouping.
_FW_GROUPS = re.compile(r"(?<![0-9０-９])[0-9０-９]{1,3}(?:，[0-9０-９]{3})+(?![0-9０-９])")


def _cn_int(text: str) -> int | None:
    """Integer value of a plain Chinese numeral below 10 000 (``二百五十`` -> 250), else None."""
    total, num, prev_digit = 0, None, False
    for ch in text:
        if ch in _CN_DIGITS:
            if prev_digit and _CN_DIGITS[ch] and num:
                return None                            # "二五": digit after digit
            num, prev_digit = _CN_DIGITS[ch], True
        elif ch in _CN_UNITS:
            total += (1 if num is None else num) * _CN_UNITS[ch]
            num, prev_digit = None, False
        else:
            return None
    return total + (num or 0)


class UnsupportedNumber(ValueError):
    """A number the whitelist cannot compare exactly (too long, exponent out of range, or a
    Chinese numeral spelling a value). ``excerpt`` is at most 20 characters."""

    def __init__(self, excerpt: str) -> None:
        self.excerpt = excerpt[:_EXCERPT]
        super().__init__(f"unsupported number: {self.excerpt}")


def excerpt(text: str) -> str:
    return text if len(text) <= _EXCERPT else text[:_EXCERPT - 1] + "…"


def stamp(ts: pd.Timestamp) -> str:
    ts = pd.Timestamp(ts)
    return ts.strftime("%Y-%m-%d") if ts == ts.normalize() else ts.strftime("%Y-%m-%d %H:%M")


def _number_key(sign: str, int_part: str, frac: str, exp: str) -> tuple[int, str, int]:
    """Lossless ``(sign, significant digits without trailing zeros, exponent)``; ``0`` is
    ``(0, "", 0)``. Raises :class:`UnsupportedNumber` past 80 raw characters or a normalised
    |exponent| > 400 -- checked before any arithmetic, so a short token never allocates a long value."""
    digits = int_part.replace(",", "") + frac
    raw = (sign or "") + digits + (f"e{exp}" if exp else "")
    if len(digits) > MAX_NUMBER_CHARS:
        raise UnsupportedNumber(excerpt(raw))
    e = 0
    if exp:
        mag = exp.lstrip("+-").lstrip("0")
        if len(mag) > 4:
            raise UnsupportedNumber(excerpt(raw))
        e = int(exp)
    sig = digits.lstrip("0")
    e -= len(frac)
    stripped = sig.rstrip("0")
    e += len(sig) - len(stripped)
    if not stripped:
        return (0, "", 0)
    if abs(e) > MAX_NUMBER_EXPONENT:
        raise UnsupportedNumber(excerpt(raw))
    return (-1 if sign in ("-", "负") else 1, stripped, e)


def _render(key: tuple[int, str, int]) -> str:
    """Canonical text of a key -- a bijection: positional up to 40 characters (``0.0000634``),
    else ``<digits>e<exp>`` (``175e-41``); never a long expansion."""
    sign, digits, e = key
    if not sign:
        return "0"
    if e >= 0 and len(digits) + e <= _POSITIONAL_MAX:
        body = digits + "0" * e
    elif e < 0 and -e < len(digits):
        body = f"{digits[:e]}.{digits[e:]}"
    elif e < 0 and 2 - e <= _POSITIONAL_MAX:
        body = "0." + "0" * (-e - len(digits)) + digits
    else:
        body = f"{digits}e{e}"
    return ("-" if sign < 0 else "") + body


def _canonical(tok: str) -> str:
    """Canonical rendering of a plain decimal literal (``83.0`` -> ``83``, ``-0`` -> ``0``)."""
    sign = tok[0] if tok[:1] in "+-" else ""
    int_part, _, frac = tok.lstrip("+-").partition(".")
    return _render(_number_key(sign, int_part, frac, ""))


def scan_numbers(text: str) -> tuple[list[str], list[str]]:
    """``(tokens, unsupported)`` of ``text``; see :func:`extract_numbers`. ``unsupported`` holds
    short excerpts (<= 20 chars) of numbers that cannot be compared exactly."""
    grouped = _FW_GROUPS.sub(lambda m: m.group().replace("，", ","), text or "")
    folded = unicodedata.normalize("NFKC", grouped.replace("\uff0c", "、")).replace("\u2212", "-")
    out: list[str] = []
    bad: list[str] = []
    for m in _TOKEN.finditer(folded):
        if m["y"]:
            tok = f"{m['y']}-{int(m['m']):02d}-{int(m['d']):02d}"
            if m["hh"]:
                tok += f" {int(m['hh']):02d}:{m['mi']}"
        elif m["ym_y"]:
            tok = f"{m['ym_y']}-{int(m['ym_m']):02d}"
        elif m["md_m"]:
            tok = f"{int(m['md_m']):02d}-{int(m['md_d']):02d}"
        elif m["th"]:
            tok = f"{int(m['th']):02d}:{m['tm']}"
        else:
            frac = m["frac"] or m["lead"] or ""
            try:
                if len(m["num"]) > MAX_NUMBER_CHARS:
                    raise UnsupportedNumber(excerpt(m["num"]))
                tok = _render(_number_key(m["sign"] or "", m["int"] or "", frac, m["exp"] or ""))
            except UnsupportedNumber as exc:
                bad.append(exc.excerpt)
                continue
            if m["pct"]:
                tok += "%"
        out.append(tok)
    for m in _CN_RUN.finditer(folded):
        n, after = m["n"], folded[m.end():m.end() + 1]
        value = _cn_int(n)
        if m["pct"] or "点" in n or (n[0] in _CN_D + "十" and ("万" in n or "亿" in n)):
            bad.append(excerpt(m.group()))
        elif n in ("一", "两") or (n == "十" and after == "分") or value is None:
            continue
        elif after and after in _CN_WINDOW and folded[m.start() - 1:m.start()] != "月":
            out.append(str(value))
        elif (after and after in _CN_UNIT_AFTER) or _CN_VALUE_BEFORE.search(folded[max(0, m.start() - 8):m.start()]):
            bad.append(excerpt(m.group()))
    return out, bad


def extract_numbers(text: str) -> list[str]:
    """Canonical number tokens of ``text``, compared whole by the LLM whitelist.

    Full-width forms are folded (NFKC; U+2212 is a minus). Dates and times stay one token (``2024-08-09``,
    ``2024-08-09 10:30``, ``2024-08``, ``08-09``, ``10:30``); a number keeps its sign (also right
    after a CJK character) and is keyed losslessly by ``(sign, digits, exponent)`` -- thousands
    separators, a leading point and exponents included, so ``1,234.50`` and ``1.2345e3`` are both
    ``1234.5``, ``.5`` is ``0.5``, ``1e-2`` is ``0.01``, ``负0.4`` is ``-0.4``; a trailing ``%``
    is kept (``80%``). A full-width comma groups thousands only in a valid 3-digit grouping
    (``３，２２２``), else it separates (``20，60``). Chinese window counts (``二十根``) are tokens;
    numbers past 80 characters or |exponent| 400 are left out (see :func:`scan_numbers`).
    """
    return scan_numbers(text)[0]


def _date_parts(tok: str) -> list[str]:
    """Shorter spellings of a full date token the narrative may use: year, year-month, month-day,
    time of day."""
    date, _, time = tok.partition(" ")
    y, mo, d = date.split("-")
    return [y, f"{y}-{mo}", f"{mo}-{d}", *([time] if time else [])]


_DATE_TOKEN = re.compile(r"\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?")


def _jsonable(v):
    if isinstance(v, float) and math.isinf(v):
        return "inf" if v > 0 else "-inf"
    return v


def _latest_entry(frame: TrendFrame, key: str, i: int) -> dict[str, float | int | None]:
    row = {f: frame.column(key, f)[i] for f in FIELDS}
    return {
        "value": round_sig(row["value"]),
        "pct": pct100(row["pct"]),
        "pct_n": int(row["pct_n"]),
        "chg": round_sig(row["chg"]),
        "streak": None if math.isnan(row["streak"]) else int(row["streak"]),
    }


@dataclass(frozen=True)
class TrendBrief:
    subject: Subject
    as_of: pd.Timestamp
    profile: str
    latest: Mapping[str, Mapping[str, float | int | None]]
    recent: Mapping[str, tuple]
    labels: Labels
    coverage: Mapping[str, str]
    spec: TrendProfile = field(repr=False, compare=False, default=None)  # type: ignore[assignment]

    # ---------------------------------------------------------------- JSON
    def _recent_columns(self, detail: Detail) -> list[str]:
        if detail == "full":
            return list(self.recent)
        keys = (self.spec.short.key, self.spec.long.key)
        return ["date", "close", *(f"{k}.pct" for k in keys)]

    def to_jsonable(self, detail: Detail = "full", recent: int | None = None) -> dict:
        if detail not in DETAILS:
            raise ValueError(f"detail must be one of {', '.join(DETAILS)}")
        out: dict = {"as_of": stamp(self.as_of), "profile": self.profile, "labels": self.labels.to_jsonable()}
        if detail == "labels":
            out["pct"] = {k: v["pct"] for k, v in self.latest.items()}
            return out
        out["latest"] = {k: {f: _jsonable(x) for f, x in v.items()} for k, v in self.latest.items()}
        out["coverage"] = dict(self.coverage)
        rows = len(self.recent["date"])
        n = rows if recent is None else max(0, min(int(recent), rows))
        if n:
            out["recent"] = {c: [_jsonable(x) for x in self.recent[c][rows - n:]]
                             for c in self._recent_columns(detail)}
        return out

    # ---------------------------------------------------------------- prompt
    def to_prompt(self) -> str:
        spec, lab = self.spec, self.labels
        name = f"{self.subject.name}（{self.subject.code}）" if self.subject.name else self.subject.code
        lines = [
            f"标的：{name}　截至：{stamp(self.as_of)}　口径：{self.profile}",
            (
                "口径说明：窗口单位为根 K 线；斜率=加权对数回归斜率年化后乘 R²；效率=位移×路径效率；"
                "RSRS=高低点回归斜率的 z 分数。数值只看正负，不设原值阈值。"
                f"分位=当前值在自身最近 {spec.percentile_window} 根中的中位秩分位（0-100，"
                f"样本少于 {spec.percentile_min_periods} 根时无分位），相对自身历史，单边市中会漂移；"
                f"变化=与 {spec.change_lag} 根前之差；同号根数=截至当根连续同号的根数。"
            ),
            "指标："
            + "；".join(f"{i.key}={i.display}（{i.scorer}，n={i.n}，"
                       f"{'短期' if i.role == 'short' else '长期' if i.role == 'long' else '佐证'}）"
                       for i in spec.indicators),
            "",
            "确定性结论（规则计算，不可改判）：",
            f"- 方向：{lab.direction}（{DIRECTION_TEXT[lab.direction]}）",
            f"- 方向较上一根：{DIRECTION_CHANGE_TEXT[lab.direction_change]}",
            f"- 短期指标同侧持续：{'—' if lab.regime_bars is None else f'{lab.regime_bars} 根'}",
            f"- 强弱：{lab.strength}（{STRENGTH_TEXT[lab.strength]}）",
            f"- 背离：{lab.divergence}（{DIVERGENCE_TEXT[lab.divergence]}，回看 {spec.divergence_lookback} 根）",
            "依据：",
            *(f"- {r}" for r in lab.reasons),
            "",
            "最新指标：",
            "| 指标 | 值 | 分位 | 样本 | 变化 | 同号根数 | 覆盖 |",
            "|---|---|---|---|---|---|---|",
        ]
        for key, v in self.latest.items():
            lines.append(
                f"| {key} | {num_str(v['value'])} | {num_str(v['pct'])} | {num_str(v['pct_n'])} "
                f"| {num_str(v['chg'])} | {num_str(v['streak'])} | {self.coverage[key]} |"
            )
        cols = list(self.recent)
        if self.recent["date"]:
            lines += ["", "近期（旧→新）：", "| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
            for r in range(len(self.recent["date"])):
                cells = [self.recent[c][r] if c == "date" else num_str(self.recent[c][r]) for c in cols]
                lines.append("| " + " | ".join(cells) + " |")
        return "\n".join(lines)

    def allowed_numbers(self) -> frozenset[str]:
        """The LLM whitelist: every token the prompt renders (signed values, windows, whole dates),
        the year / year-month / month-day / time of those dates, and ``<p>%`` for percentiles only."""
        allowed = set(extract_numbers(self.to_prompt()))
        for tok in list(allowed):
            if _DATE_TOKEN.fullmatch(tok):
                allowed.update(_date_parts(tok))
        pcts = [v["pct"] for v in self.latest.values()]
        pcts += [x for c, col in self.recent.items() if c.endswith(".pct") for x in col]
        allowed.update(f"{_canonical(str(p))}%" for p in pcts if p is not None)
        return frozenset(allowed)


def make_brief(frame: TrendFrame, labels: Labels, *, subject: Subject, at: int = -1) -> TrendBrief:
    size = len(frame)
    i = at + size if at < 0 else at
    if not 0 <= i < size:
        raise IndexError(f"row {at} outside a trend frame of {size} rows")
    prof = frame.profile
    latest = {ind.key: _latest_entry(frame, ind.key, i) for ind in prof.indicators}
    coverage = {}
    for key, v in latest.items():
        coverage[key] = "no_value" if v["value"] is None else ("no_pct" if v["pct"] is None else "ok")
    start = max(0, i + 1 - prof.recent)
    index = frame.data.index[start:i + 1]
    close = frame.close[start:i + 1]
    recent: dict[str, tuple] = {
        "date": tuple(stamp(t) for t in index),
        "close": tuple(round_sig(c, _CLOSE_SIG) for c in close),
    }
    for ind in prof.indicators:
        recent[f"{ind.key}.value"] = tuple(round_sig(x) for x in frame.column(ind.key, "value")[start:i + 1])
        recent[f"{ind.key}.pct"] = tuple(pct100(x) for x in frame.column(ind.key, "pct")[start:i + 1])
    return TrendBrief(
        subject=subject,
        as_of=pd.Timestamp(frame.data.index[i]),
        profile=prof.name,
        latest=latest,
        recent=recent,
        labels=labels,
        coverage=coverage,
        spec=prof,
    )
