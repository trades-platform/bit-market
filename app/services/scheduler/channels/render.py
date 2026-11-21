"""Turn a stored alert payload into the three parts of an email.

Pure: no I/O, no database, no SMTP. It takes what the ``db``/``email`` channels
already hold -- the payload plus the job's declared ``hit_fields`` -- and returns
``(subject, plain_body, html_body)``, so the rendering is testable on a machine
that cannot send mail at all.

Two email realities shape the output. Mail clients strip ``<style>`` blocks and
external CSS, so every rule is an inline attribute and the layout is a table --
the one primitive clients agree on, and the right shape for a per-target
breakdown anyway. And a client may show only the plain part, so both parts carry
the same instruments and values; an HTML-only message would arrive blank for
those readers, which is worse than the JSON dump this replaces.

Values reach here verbatim from operator-editable fields (instrument and job
names), so every one of them is escaped on the way into the markup.
"""

from __future__ import annotations

import html
import json
import math
import re
from typing import Any

from app.services.scheduler.registry import HitField

#: Readable labels for the frequencies a job can be scheduled at. The web feed
#: derives the same labels from the chart's interval table; unifying the two is
#: the follow-up recorded in this change's design.
_FREQ_LABELS = {
    "1m": "1分",
    "5m": "5分",
    "15m": "15分",
    "30m": "30分",
    "60m": "60分",
    "2h": "120分",
    "1d": "日K",
    "1w": "周K",
    "1M": "月K",
}
_BAND_LABELS = {"upper": "上轨", "lower": "下轨"}
#: Which side of a moving average a streak was counted on. Stored as the job's
#: parameter value, which is not what a reader wants to see.
_SIDE_LABELS = {"below": "下方", "above": "上方"}
#: Stored label values of the trend brief job (``trend_insight_brief``), keyed by payload key.
_TREND_LABELS = {
    "up": "向上", "down": "向下", "short_up_long_down": "短上长下",
    "short_down_long_up": "短下长上", "unknown": "未知",
}
_ENUM_LABELS: dict[str, dict[str, str]] = {
    "trend": _TREND_LABELS,
    "prev_trend": _TREND_LABELS,
    "trend_strength": {"strong": "偏强", "normal": "中性", "weak": "偏弱", "unknown": "未知"},
    "trend_divergence": {"bearish": "顶背离", "bullish": "底背离", "none": "无", "unknown": "未知"},
    "summary_source": {"llm": "LLM", "rules": "规则", "rules_fallback": "规则(回退)", "agent": "agent 讨论", "panel": "agent 讨论"},
    "pattern": {"dead_bullish": "死叉后阳线", "golden_bearish": "金叉后阴线", "any": "叉后反向K线"},
}
#: Percent-change keys: always signed with two decimals (``+1.85%``), never the
#: generic float precision.
_PCT_KEYS = frozenset({"pct_change", "lookback_pct"})

#: Payload keys shown by the row's own columns (code/name) or by the header, so
#: the generic fallback never repeats them. ``market`` is routing data for the
#: web feed's chart link, not a value a reader needs.
_HANDLED_KEYS = frozenset(
    {"code", "type", "name", "market", "frequency", "job_name", "job_display_name"}
)

_PLACEHOLDER = re.compile(r"\{(\w+)\}")

_TABLE_STYLE = "border-collapse:collapse;font-size:14px;font-family:sans-serif"
_TH_STYLE = (
    "border:1px solid #d0d7de;padding:6px 10px;background:#f6f8fa;"
    "text-align:left;white-space:nowrap"
)
_TD_STYLE = "border:1px solid #d0d7de;padding:6px 10px;white-space:nowrap"


def _format(key: str, value: Any) -> str:
    """One payload value as display text."""
    if value is None:
        return "-"
    if key == "band":
        return _BAND_LABELS.get(str(value), str(value))
    if key == "side":
        return _SIDE_LABELS.get(str(value), str(value))
    if key == "frequency":
        return _FREQ_LABELS.get(str(value), str(value))
    if key in _ENUM_LABELS:
        return _ENUM_LABELS[key].get(str(value), str(value))
    if isinstance(value, bool):
        return str(value)
    if key == "cross_days" and isinstance(value, int | float):
        # Approximate trading days: at most two decimals, no trailing zeros.
        if not math.isfinite(value):
            return "-"
        text = f"{round(float(value), 2):.2f}".rstrip("0").rstrip(".")
        return "0" if text in ("-0", "") else text
    if key in _PCT_KEYS and isinstance(value, int | float):
        if not math.isfinite(value):
            return "-"
        pct = round(float(value), 2)
        if pct == 0:
            return "0.00%"
        return f"+{pct:.2f}%" if pct > 0 else f"{pct:.2f}%"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        # Mirrors the web feed's precision so the same alert reads identically in
        # both places: four decimals for the small numbers most prices and ratios
        # are, two once the magnitude makes them noise.
        return f"{value:.4f}" if abs(value) < 10 else f"{value:.2f}"
    return str(value)


def _cell(target: dict[str, Any], field: HitField) -> str:
    """The text of one declared column for one matched instrument.

    A template is only used when every key it references was recorded. Filling a
    missing key with nothing would leave the literal text around it stranded --
    ``"MA{ma_period} {ma}"`` would render a bare ``MA`` -- so an incomplete
    template falls back to the field's own key, which is the value the column is
    named after anyway.
    """
    if not field.template:
        return _format(field.key, target.get(field.key))

    keys = _PLACEHOLDER.findall(field.template)
    if not all(key in target for key in keys):
        return _format(field.key, target.get(field.key))

    return _PLACEHOLDER.sub(
        lambda m: _format(m.group(1), target[m.group(1)]), field.template
    ).strip()


def targets_of(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The matched instruments of either payload shape, as one list.

    A universe scan aggregates under ``matched``; a single-instrument job returns
    the hit flat. A payload with neither is not an error -- it simply has no
    targets, and the caller falls back to describing it another way.
    """
    matched = payload.get("matched")
    if isinstance(matched, list):
        return [t for t in matched if isinstance(t, dict)]
    return [payload] if isinstance(payload.get("code"), str) else []


def _columns(
    targets: list[dict[str, Any]], hit_fields: tuple[HitField, ...]
) -> list[HitField]:
    """The columns to render, declared where possible and derived where not.

    A job that declares nothing still gets a populated table: the union of the
    keys its targets recorded, minus the ones the row already shows. The failure
    mode worth avoiding is a new job's alerts arriving blank.
    """
    if hit_fields:
        return [f for f in hit_fields if any(f.key in t for t in targets)]
    keys: list[str] = []
    for target in targets:
        for key in target:
            if key not in _HANDLED_KEYS and key not in keys:
                keys.append(key)
    return [HitField(key=k, label=k) for k in keys]


def _headline(payload: dict[str, Any]) -> str | None:
    """A payload's own one-line summary (strategy alerts carry one), if it has a usable one."""
    headline = payload.get("headline")
    return headline.strip() if isinstance(headline, str) and headline.strip() else None


def _notes(payload: dict[str, Any]) -> list[str]:
    notes = payload.get("notes")
    if not isinstance(notes, list):
        return []
    return [str(n) for n in notes if isinstance(n, str) and n.strip()]


def _subject(payload: dict[str, Any], targets: list[dict[str, Any]]) -> str:
    """A subject that tells two alerts from one job apart in an inbox list."""
    job = str(payload.get("job_display_name") or payload.get("job_name") or "告警")
    headline = _headline(payload)
    if headline is not None:
        # The payload summarises itself better than counts can (a strategy's 命中 is its
        # target book, and an all-cash target would otherwise read 命中 0/N).
        return f"{job} · {headline}"
    matched = payload.get("matched_count")
    scanned = payload.get("scanned")
    if matched is not None and scanned is not None:
        return f"{job} · 命中 {matched}/{scanned}"
    if len(targets) == 1:
        target = targets[0]
        name = target.get("name")
        label = f"{target['code']} {name}" if name else str(target["code"])
        return f"{job} · {label}"
    return job


def _html_body(
    payload: dict[str, Any], targets: list[dict[str, Any]], columns: list[HitField]
) -> str:
    esc = html.escape
    labels = ["代码", "名称", *(c.label for c in columns)]
    header = "".join(f'<th style="{_TH_STYLE}">{esc(label)}</th>' for label in labels)

    rows = []
    for target in targets:
        cells = [
            f'<td style="{_TD_STYLE}"><strong>{esc(str(target.get("code", "")))}</strong></td>',
            f'<td style="{_TD_STYLE}">{esc(str(target.get("name") or ""))}</td>',
            *(f'<td style="{_TD_STYLE}">{esc(_cell(target, c))}</td>' for c in columns),
        ]
        rows.append(f"<tr>{''.join(cells)}</tr>")

    table = (
        f'<table style="{_TABLE_STYLE}"><thead><tr>{header}</tr></thead>'
        f"<tbody>{''.join(rows)}</tbody></table>"
    )
    footer = f'<p style="font-size:13px;color:#57606a">{esc(_footer(payload, targets))}</p>'
    intro = ""
    headline = _headline(payload)
    if headline is not None:
        intro += f'<p style="font-size:15px;font-family:sans-serif"><strong>{esc(headline)}</strong></p>'
    notes = _notes(payload)
    if notes:
        items = "".join(f"<li>{esc(n)}</li>" for n in notes)
        intro += f'<ul style="font-size:13px;color:#57606a;font-family:sans-serif">{items}</ul>'
    # A complete document rather than a bare fragment: most clients tolerate a
    # fragment, but the ones that do not render it as escaped text.
    return (
        '<html><head><meta charset="utf-8"></head>'
        f"<body>{intro}{table}{footer}</body></html>"
    )


def _footer(payload: dict[str, Any], targets: list[dict[str, Any]]) -> str:
    matched = payload.get("matched_count")
    scanned = payload.get("scanned")
    if matched is not None and scanned is not None:
        return f"扫描 {scanned} 个标的，命中 {matched} 个。"
    return f"命中 {len(targets)} 个标的。"


def _plain_body(
    payload: dict[str, Any], targets: list[dict[str, Any]], columns: list[HitField]
) -> str:
    lines = []
    headline = _headline(payload)
    if headline is not None:
        lines.append(headline)
    lines.extend(f"- {note}" for note in _notes(payload))
    if lines:
        lines.append("")
    for target in targets:
        name = target.get("name")
        head = f"{target.get('code', '')} {name}".strip() if name else str(target.get("code", ""))
        details = "  ".join(f"{c.label} {_cell(target, c)}" for c in columns)
        lines.append(f"{head}  {details}".rstrip())
    lines.append("")
    lines.append(_footer(payload, targets))
    return "\n".join(lines)


def render_alert(
    payload: dict[str, Any], hit_fields: tuple[HitField, ...] = ()
) -> tuple[str, str, str]:
    """``(subject, plain_body, html_body)`` for one alert payload."""
    targets = targets_of(payload)
    subject = _subject(payload, targets)
    if not targets:
        # An unfamiliar shape still delivers something readable rather than
        # raising inside a notification channel.
        body = json.dumps(payload, ensure_ascii=False, indent=2)
        return (
            subject,
            body,
            '<html><head><meta charset="utf-8"></head>'
            f"<body><pre>{html.escape(body)}</pre></body></html>",
        )

    columns = _columns(targets, hit_fields)
    return subject, _plain_body(payload, targets, columns), _html_body(payload, targets, columns)
