"""Built-in job: daily trend brief (scores, rule labels, a short narrative) per instrument.

Runs :func:`app.services.trend_insight.analyze_trends` over a resolved universe, on bars read
through the scheduler's kline accessor (so the fetch shares the process cache and the tickflow
budget with every other job), and narrates each brief with an LLM or the rules template.

``notify`` decides which instruments enter the alert: ``on_change`` (default) only those whose
direction label differs from the preceding bar's (``labels.direction_changed``), ``always`` every
instrument with a brief. Nothing to report means a null payload -- the run is silent and
``job_runs`` still records it. Only instruments that will be reported are sent to the LLM.

Stateless and idempotent: the change is derived from the bar series itself, never from what an
earlier run stored, so a re-run on the same day reports the same instruments.

Degradation, never a failed batch: an unavailable provider narrates everything with the rules
template (said in ``notes``); one LLM failure is that instrument's ``rules_fallback``; a failed
or empty fetch is listed in ``notes`` (when there is a payload) and leaves the other instruments
alone; the run's ``state`` always records the failures (no-data vs error counts, the first reason),
so a silent run still shows a backend outage.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from core_data import Frequency

from app.crud.llm_provider import resolve_provider
from app.models.instrument import InstrumentType
from app.services.scheduler.context import JobContext, KlineAccessor
from app.services.scheduler.jobs.choices import SCOPE_TYPE_OPTIONS
from app.services.scheduler.registry import HitField, ParamField, ParamOption, job_registry
from app.services.scheduler.universe import resolve_universe
from app.services.trend_insight import (
    PROFILES,
    FetchResult,
    LlmSummarizer,
    RulesSummarizer,
    Subject,
    Summarizer,
    Summary,
    TrendBrief,
    TrendReport,
    analyze_trends,
    display_label,
    one_line,
    profile_names,
    resolve_profile,
    result_from_kline,
)
from app.services.trend_insight.brief import stamp

JOB_NAME = "trend_insight_brief"
#: Universe ceiling: every reported instrument may cost one LLM call.
MAX_INSTRUMENTS = 100
SUMMARIZE_CONCURRENCY = 2
LLM_TIMEOUT_S = 60.0
_MAX_DETAIL = 200

_PROFILE_OPTIONS = tuple(
    ParamOption(value=name, label=name if name in PROFILES else f"默认（{resolve_profile(name).name}）")
    for name in profile_names()
)
_SUMMARIZER_OPTIONS = (
    ParamOption(value="llm", label="LLM 小结"),
    ParamOption(value="rules", label="规则小结"),
)
_NOTIFY_OPTIONS = (
    ParamOption(value="on_change", label="方向变化时"),
    ParamOption(value="always", label="每次全发"),
)
_SUMMARIZERS = tuple(o.value for o in _SUMMARIZER_OPTIONS)
_TYPES = tuple(t.value for t in InstrumentType)
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_NOTIFIES = tuple(o.value for o in _NOTIFY_OPTIONS)


class KlineBarsSource:
    """:class:`~app.services.trend_insight.BarsSource` over the scheduler's kline accessor."""

    def __init__(self, kline: KlineAccessor, freq: str) -> None:
        self._kline, self._freq = kline, freq

    async def fetch_many(self, subjects: Sequence[Subject], bars: int) -> Mapping[str, FetchResult]:
        try:
            got = await self._kline.fetch_many(
                [s.code for s in subjects], self._freq, bars=bars,
                markets={s.code: s.market for s in subjects},
            )
        except Exception as exc:  # noqa: BLE001 - a failed fetch is every subject's error, not the job's
            detail = _clip(f"{type(exc).__name__}: {exc}")
            return {s.code: FetchResult("error", detail=detail) for s in subjects}
        out: dict[str, FetchResult] = {}
        for s in subjects:
            try:
                out[s.code] = result_from_kline(got.get(s.code))
            except Exception as exc:  # noqa: BLE001 - one malformed frame never fails the batch
                out[s.code] = FetchResult("error", detail=_clip(f"{type(exc).__name__}: {exc}"))
        return out


class _NotifiedOnly:
    """Spends the LLM only on briefs that will be reported; the rest get the free rules text."""

    def __init__(self, inner: Summarizer, notify: str) -> None:
        self._inner, self._notify, self._rules = inner, notify, RulesSummarizer()

    async def summarize(self, brief: TrendBrief) -> Summary:
        if _notified(brief, self._notify):
            return await self._inner.summarize(brief)
        return await self._rules.summarize(brief)


def _notified(brief: TrendBrief | None, notify: str) -> bool:
    if brief is None:
        return False
    return notify == "always" or brief.labels.direction_changed


def _clip(text: str) -> str:
    return text if len(text) <= _MAX_DETAIL else text[: _MAX_DETAIL - 1] + "…"


def _choice(name: str, value: Any, allowed: tuple[str, ...]) -> str:
    text = str(value)
    if text not in allowed:
        raise ValueError(f"`{name}` must be one of {'/'.join(allowed)} (got '{text}')")
    return text


def _positive_int(name: str, value: Any) -> int | None:
    """``None``/``""`` is unset; else a positive int or its canonical string -- never a bool/float."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.isdigit() and str(int(value)) == value:
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"`{name}` must be a positive integer (got {value!r})")
    return value


def _target_codes(value: Any) -> list[dict[str, str]] | None:
    """``codes`` as ``{type, code}`` dicts, ``None`` when unset; the shape ``resolve_universe`` reads."""
    if value is None or value == "" or value == []:
        return None
    if not isinstance(value, list):
        raise ValueError("`codes` must be a list of {type, code} entries")  # noqa: TRY004 - the save path reports ValueError
    if len(value) > MAX_INSTRUMENTS:
        raise ValueError(f"`codes` lists {len(value)} instruments; at most {MAX_INSTRUMENTS}")
    out: list[dict[str, str]] = []
    for i, item in enumerate(value):
        if isinstance(item, dict):
            type_value, code = item.get("type"), item.get("code")
        elif isinstance(item, list | tuple) and len(item) == 2:
            type_value, code = item
        else:
            raise ValueError(f"`codes[{i}]` must be {{type, code}} or [type, code] (got {item!r})")
        if not isinstance(type_value, str) or type_value not in _TYPES:
            raise ValueError(f"`codes[{i}].type` must be one of {'/'.join(_TYPES)} (got {type_value!r})")
        if not isinstance(code, str) or not code.strip():
            raise ValueError(f"`codes[{i}].code` must be a non-empty string (got {code!r})")
        out.append({"type": type_value, "code": code.strip()})
    return out


def _email_params(email_config: Any, email_to: Any) -> None:
    """The email channel's own ``params`` keys (``channels/email.py``), checked rather than ignored."""
    if email_config not in (None, "") and not isinstance(email_config, str):
        raise ValueError(f"`email_config` must be an SMTP config name (got {email_config!r})")
    if email_to is None or email_to == []:  # unset; "" is an (invalid) address, not "unset"
        return
    recipients = [email_to] if isinstance(email_to, str) else email_to
    if not isinstance(recipients, list) or not all(
        isinstance(r, str) and _EMAIL.fullmatch(r) for r in recipients
    ):
        raise ValueError(f"`email_to` must be a list of email addresses (got {email_to!r})")


def validate(
    *,
    code: str | None = None,
    frequency: str,
    profile: str = "default",
    summarizer: str = "llm",
    provider_id: int | None = None,
    notify: str = "on_change",
    group_id: int | None = None,
    scope_type: str | None = None,
    codes: list[Any] | None = None,
    email_config: str | None = None,
    email_to: list[str] | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Check and normalise the params -- the one parser behind save (``crud._validate``) and run."""
    freq = Frequency(frequency).value
    profile = _choice("profile", profile, profile_names())
    prof = resolve_profile(profile)
    if prof.freq is not None and prof.freq != freq:
        raise ValueError(f"`profile` {profile} reads {prof.freq} bars; the job's frequency is {freq}")
    summarizer = _choice("summarizer", summarizer, _SUMMARIZERS)
    notify = _choice("notify", notify, _NOTIFIES)
    provider = _positive_int("provider_id", provider_id)
    _email_params(email_config, email_to)

    single = code.strip() if isinstance(code, str) else code
    group = _positive_int("group_id", group_id)
    scope = None if scope_type in (None, "") else _choice("scope_type", scope_type, _TYPES)
    target_codes = _target_codes(codes)
    has_universe = group is not None or scope is not None or target_codes is not None
    if single and has_universe:
        raise ValueError(f"{JOB_NAME} takes either a `code` or a group/scope/codes target, not both")
    if not single and not has_universe:
        raise ValueError(f"{JOB_NAME} requires a `code` or a group/scope/codes target")

    return {
        "freq": freq,
        "profile": prof,
        "summarizer": summarizer,
        "provider_id": provider,
        "notify": notify,
        "target": {"code": str(single)} if single else {
            "scope_type": scope, "group_id": group, "codes": target_codes,
        },
    }


async def _make_summarizer(ctx: JobContext, kind: str, provider_id: int | None) -> tuple[Summarizer, str | None]:
    if kind == "rules":
        return RulesSummarizer(), None
    try:
        provider = await resolve_provider(ctx.db, provider_id)
    except Exception as exc:  # noqa: BLE001 - no usable provider degrades every summary to rules
        return RulesSummarizer(), f"LLM 不可用，全部改用规则小结：{_clip(str(exc))}"
    return LlmSummarizer(provider, timeout_s=LLM_TIMEOUT_S), None


def _hit(report: TrendReport, member_type: str, freq: str) -> dict[str, Any]:
    brief, summary = report.brief, report.summary
    assert brief is not None
    lab, spec = brief.labels, brief.spec
    hit: dict[str, Any] = {
        "code": report.subject.code,
        "type": member_type,
        "name": display_label(report.subject.name),
        "frequency": freq,
        "as_of": stamp(brief.as_of),
        "profile": brief.profile,
        "trend": lab.direction,
    }
    if lab.direction_changed:
        hit["prev_trend"] = lab.previous_direction
    hit |= {
        "trend_strength": lab.strength,
        "trend_divergence": lab.divergence,
        "short_pct": brief.latest[spec.short.key]["pct"],
        "long_pct": brief.latest[spec.long.key]["pct"],
    }
    if summary is not None:
        hit |= {
            "summary_headline": summary.headline,
            "summary_text": summary.text,
            "summary_source": summary.source,
        }
        if summary.fallback_reason:
            hit["fallback_reason"] = summary.fallback_reason
    return hit


def _failure_note(report: TrendReport) -> str:
    who = f"{report.subject.code} {display_label(report.subject.name)}".strip()
    if report.status == "no_data":
        return f"{who}：无行情数据" + (f"（{report.error}）" if report.error else "")
    return f"{who}：取数/计算失败（{_clip(report.error or 'unknown')}）"


def _payload(
    reports: list[TrendReport], types: Mapping[str, str], freq: str, notify: str, notes: list[str]
) -> dict[str, Any] | None:
    reported = [r for r in reports if _notified(r.brief, notify)]
    if not reported:
        return None
    notes = [*notes, *(_failure_note(r) for r in reports if r.brief is None)]
    hits = [_hit(r, types.get(r.subject.code, ""), freq) for r in reported]
    if len(hits) == 1:
        hit, summary = hits[0], reported[0].summary
        flat = dict(hit)
        if summary is not None:
            flat["headline"] = summary.headline
            notes = [summary.text, *notes]
        return {**flat, "notes": notes, "scanned": len(reports), "matched_count": 1}
    for r in reported:
        if r.summary is not None:
            name = display_label(r.subject.name)
            who = f"{name}（{r.subject.code}）" if name else r.subject.code
            notes.append(f"{who}：{r.summary.text}")
    return {"matched": hits, "scanned": len(reports), "matched_count": len(hits), "notes": notes}


@job_registry.job(
    name=JOB_NAME,
    label="趋势小结",
    description=(
        "对单个标的或某分组/类型计算趋势打分(斜率/效率/RSRS 及其历史分位)与确定性方向标签,"
        "再由 LLM(或规则模板)写一段小结。默认只在方向较上一根改变时提醒(notify=on_change),"
        "改为 always 则每次运行对每个标的都发。LLM 不可用时整体回落规则小结;单个标的取数失败只记入备注。"
        f"标的数上限 {MAX_INSTRUMENTS};口径(profile)的周期须与任务周期一致。"
    ),
    requires_code=False,
    supports_group=True,
    params=(
        ParamField(
            name="profile",
            label="打分口径",
            type="enum",
            default="default",
            options=_PROFILE_OPTIONS,
            help="注册的趋势口径;其周期须与任务周期一致(d1_default 为日线)。",
        ),
        ParamField(
            name="summarizer",
            label="小结方式",
            type="enum",
            default="llm",
            options=_SUMMARIZER_OPTIONS,
            help="llm=由 LLM 依据确定性简报撰写(校验失败回落规则);rules=规则模板。",
        ),
        ParamField(
            name="provider_id",
            label="LLM 预设 ID",
            type="int",
            help="留空使用默认 LLM 预设;仅 summarizer=llm 时使用。",
        ),
        ParamField(
            name="notify",
            label="提醒条件",
            type="enum",
            default="on_change",
            options=_NOTIFY_OPTIONS,
            help="on_change=仅方向较上一根改变的标的进入提醒;always=每个有数据的标的都发。",
        ),
        ParamField(
            name="group_id",
            label="分组 ID",
            type="int",
            help="分析某个自选分组的全部成员;与单个代码二选一。",
        ),
        ParamField(
            name="scope_type",
            label="标的类型",
            type="enum",
            options=SCOPE_TYPE_OPTIONS,
            help="分析某一类标的;留空表示不按类型过滤。",
        ),
    ),
    hit_fields=(
        # A changed direction reads as "from → to"; an unchanged one (notify=always) records no
        # prev_trend, so the template falls back to the direction alone.
        HitField(key="trend", label="方向", template="{prev_trend}→{trend}"),
        HitField(key="trend_strength", label="强弱"),
        HitField(key="short_pct", label="短期分位"),
        HitField(key="long_pct", label="长期分位"),
        HitField(key="trend_divergence", label="背离"),
        HitField(key="summary_headline", label="小结"),
        HitField(key="summary_source", label="来源"),
    ),
    name_template="趋势小结({notify})",
    validate_params=validate,
)
async def trend_insight_brief(
    ctx: JobContext,
    _state: dict[str, Any] | None,
    *,
    code: str | None = None,
    frequency: str,
    profile: str = "default",
    summarizer: str = "llm",
    provider_id: int | None = None,
    notify: str = "on_change",
    group_id: int | None = None,
    scope_type: str | None = None,
    codes: list[Any] | None = None,
    **_: Any,
) -> dict[str, Any]:
    checked = validate(
        code=code, frequency=frequency, profile=profile, summarizer=summarizer,
        provider_id=provider_id, notify=notify, group_id=group_id, scope_type=scope_type, codes=codes,
    )
    freq, notify = checked["freq"], checked["notify"]
    members = await resolve_universe(ctx.db, **checked["target"])
    types: dict[str, str] = {}
    subjects: list[Subject] = []
    for m in members:
        if m.code not in types:
            types[m.code] = m.type
            subjects.append(Subject(m.code, one_line(m.name), m.market))
    if len(subjects) > MAX_INSTRUMENTS:
        raise ValueError(f"the universe holds {len(subjects)} instruments; at most {MAX_INSTRUMENTS}")

    inner, note = await _make_summarizer(ctx, checked["summarizer"], checked["provider_id"])
    reports = await analyze_trends(
        subjects, KlineBarsSource(ctx.kline, freq), checked["profile"],
        summarizer=_NotifiedOnly(inner, notify), summarize_concurrency=SUMMARIZE_CONCURRENCY,
    )
    payload = _payload(reports, types, freq, notify, [note] if note else [])
    return {"state": _run_state(reports, payload), "payload": payload}


def _run_state(reports: list[TrendReport], payload: dict[str, Any] | None) -> dict[str, Any]:
    """Batch diagnostics, kept even when the run is silent (a null payload carries no notes)."""
    failed = [r for r in reports if r.brief is None]
    state: dict[str, Any] = {
        "scanned": len(reports),
        "matched_count": payload["matched_count"] if payload else 0,
        "failed": len(failed),
        "no_data": sum(1 for r in failed if r.status == "no_data"),
        "errors": sum(1 for r in failed if r.status != "no_data"),
    }
    if failed:
        first = next((r for r in failed if r.status != "no_data"), failed[0])
        state["first_failure"] = _failure_note(first)
    return state
