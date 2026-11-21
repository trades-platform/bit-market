"""Web-edited trend agent presets (``trend_agent_presets``).

A row is an :class:`~app.services.trend_insight.agent.AgentPreset` in its ``from_mapping`` shape,
checked by the same ``validate_preset`` rules (:func:`preset_problems`) against the operator's
``AgentLimits`` -- on save, and again every time the presets are loaded (a row saved under looser
limits is then left out, never run). A claude seat names an ``llm_providers`` row: saving copies
that row's ``base_url``/``model`` into the seat (the pin :func:`check_provider` compares at run
time), so editing the provider afterwards stops the preset until it is saved again. No key is ever
read into, stored in or returned from a preset.

Every read-then-write of the presets (and of a job naming one) runs inside
:func:`lock_agent_presets`; everything sent to a client goes through :func:`preset_dto` /
:func:`pin_dto` / :func:`problem` (typed whitelisted fields, fixed problem codes, safe addresses).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.crypto import decrypt
from app.models.llm_provider import LlmProvider
from app.models.scheduled_job import ScheduledJob
from app.models.trend_agent_preset import TrendAgentLock, TrendAgentPreset
from app.services.scheduler.agent_chain import AGENT_JOB, preset_id_of
from app.services.strategy.momentum.errors import ConfigurationError
from app.services.trend_insight.agent import (
    _MODEL,
    AgentLimits,
    AgentPreset,
    AgentSeat,
    ProviderMismatch,
    base_url_problem,
    check_providers,
    preset_problems,
)

#: A web preset id (stricter than a configured one: also a valid polyagent participant name).
DB_ID = re.compile(r"[a-z][a-z0-9_-]{0,22}")
EDITABLE_KEYS = frozenset({
    "id", "label", "enabled", "restricted", "coordinator", "roles", "max_rounds",
    "turn_timeout", "total_timeout", "summary_timeout", "start_timeout",
})
_TIMEOUTS = ("turn_timeout", "total_timeout", "summary_timeout", "start_timeout")


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def lock_agent_presets(db: AsyncSession) -> None:
    """Start ``db``'s transaction by updating the one ``trend_agent_locks`` row: on SQLite that
    takes the database write lock (a second writer waits under ``busy_timeout``), on PostgreSQL the
    row lock -- held until commit/rollback. Every transaction that reads the presets or their job
    references and writes on that basis calls this first, then checks and writes, then commits once,
    so two such transactions never interleave (a preset delete and a job naming it cannot both pass).

    The update must be the transaction's first statement (a SQLite WAL reader that already holds a
    snapshot cannot be upgraded once another writer committed), so a transaction this session has
    open for reads only is ended first; rows read before must be re-read afterwards."""
    if db.new or db.dirty or db.deleted:
        raise RuntimeError("lock_agent_presets must run before any change in the session")
    if db.in_transaction():
        await db.commit()
    result = await db.execute(
        update(TrendAgentLock).where(TrendAgentLock.id == 1).values(n=TrendAgentLock.n + 1)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:  # a database init_db has not seeded (tests building tables by hand)
        db.add(TrendAgentLock(id=1, n=1))
        await db.flush()


# ---- problems: fixed codes, a field path, a fixed text -- never a value or an exception text ----

PROBLEM_TEXT: dict[str, str] = {
    "body_not_object": "请求体必须是一个对象",
    "unknown_field": "包含未知字段",
    "id_required": "更新时须给出 id",
    "id_immutable": "id 不可修改",
    "id_invalid": "id 须为小写字母开头,由小写字母/数字/_/- 组成,至多 23 位",
    "id_taken": "id 已存在",
    "id_taken_config": "id 已被服务端配置 (.env) 中的预设使用",
    "config_readonly": "该预设来自服务端配置 (.env 的 TREND_AGENT_PRESETS),请在 .env 中修改",
    "config_conflict": "id 与服务端配置 (.env) 中的预设相同,以 .env 为准,此预设不生效",
    "not_found": "agent 预设不存在",
    "invalid_shape": "配置结构无效",
    "timestamp_invalid": "时间字段损坏,请重新保存或删除",
    "label_invalid": "名称须为非空文本,不含控制字符且不超过长度上限",
    "flag_invalid": "须为布尔值",
    "kind_not_allowed": "agent 类型不在允许范围内",
    "model_invalid": "模型名无效",
    "provider_required": "claude 座位须选择 LLM provider",
    "provider_only_claude": "只有 claude 座位可以指定 provider",
    "pin_incomplete": "provider 快照缺失或地址不合规,请重新校验并确认",
    "provider_missing": "LLM provider 不存在",
    "provider_disabled": "LLM provider 已停用",
    "provider_protocol": "LLM provider 不是 anthropic 协议",
    "provider_no_key": "LLM provider 没有可用的 API key",
    "provider_changed": "provider 已变更,需重新保存",
    "provider_unavailable": "provider 不可用",
    "pin_missing": "请先校验并确认 provider 快照",
    "pin_format": "确认令牌格式无效",
    "pin_stale": "provider 在确认后已变更或令牌已过期,请重新校验并确认",
    "roles_empty": "至少需要一个成员",
    "roles_over_limit": "成员数超过上限 (max_roles)",
    "role_invalid": "成员配置无效",
    "role_name_invalid": "成员名须为小写字母开头的 1-23 位标识,且不能为 coordinator",
    "role_name_duplicate": "成员名重复",
    "role_label_invalid": "成员显示名须为非空文本,不含控制字符且不超过长度上限",
    "role_focus_invalid": "成员职责须为非空文本,不含控制字符且不超过长度上限",
    "role_agent_missing": "成员须配置 agent",
    "max_rounds_invalid": "轮数须为正整数",
    "max_rounds_over_limit": "轮数超过上限 (max_rounds)",
    "timeout_invalid": "超时须为正的有限秒数",
    "timeout_over_limit": "超时超过上限",
    "budget_over_limit": "启动+总时长+小结超时与宽限之和超过 3600 秒",
    "referenced_by_jobs": "预设被定时任务引用,请先修改这些任务的 agent_id",
    "disabled_by_limits": "agent 总开关关闭 (TREND_AGENT_LIMITS.enabled=false)",
    "unsafe_url": "地址含用户信息或查询参数,不显示",
    "invalid": "配置无效",
}


def problem(code: str, path: str = "") -> dict[str, str]:
    """One problem as every response carries it: a fixed ``code``, the field ``path`` (indexes, never
    a submitted value) and the code's fixed ``message``."""
    code = code if code in PROBLEM_TEXT else "invalid"
    return {"code": code, "path": path, "message": PROBLEM_TEXT[code]}


def problems_text(problems: Iterable[Mapping[str, str]]) -> str:
    return ";".join(f"{p['path']}: {p['message']}" if p.get("path") else p["message"] for p in problems)


#: core message (after its seat/role prefix) -> code; first match wins.
_SEAT_CODES = (
    ("kind ", "kind_not_allowed"), ("invalid model name", "model_invalid"),
    ("a claude agent needs `provider_id`", "provider_required"), ("a claude agent pins its provider", "pin_incomplete"),
    ("only claude agents", "provider_only_claude"), ("needs an agent", "role_agent_missing"),
    ("the name must match", "role_name_invalid"), ("used twice", "role_name_duplicate"),
    ("label", "role_label_invalid"), ("focus", "role_focus_invalid"),
)


def _core_problem(message: str, preset: AgentPreset) -> dict[str, str]:
    """Project one :func:`preset_problems` message onto a code and a path (by role index)."""
    if message.startswith("coordinator: "):
        rest = message[len("coordinator: "):]
        return problem(next((c for k, c in _SEAT_CODES if rest.startswith(k)), "invalid"), "coordinator")
    for i, role in enumerate(preset.roles):
        prefix = f"role {role.name!r}: "
        if message.startswith(prefix):
            rest = message[len(prefix):]
            code = next((c for k, c in _SEAT_CODES if rest.startswith(k)), "role_invalid")
            sub = {"role_name_invalid": ".name", "role_name_duplicate": ".name", "role_label_invalid": ".label",
                   "role_focus_invalid": ".focus", "role_invalid": ""}.get(code, ".agent")
            return problem(code, f"roles[{i}]{sub}")
    for head, code, path in (
        ("id ", "id_invalid", "id"), ("label", "label_invalid", "label"),
        ("enabled", "flag_invalid", "enabled"), ("restricted", "flag_invalid", "restricted"),
        ("an agent needs at least one role", "roles_empty", "roles"),
    ):
        if message.startswith(head):
            return problem(code, path)
    if "exceed max_roles" in message:
        return problem("roles_over_limit", "roles")
    if message.startswith("max_rounds"):
        return problem("max_rounds_over_limit" if "exceeds" in message else "max_rounds_invalid", "max_rounds")
    if message.startswith("start_timeout + "):
        return problem("budget_over_limit", "total_timeout")
    for name in _TIMEOUTS:
        if message.startswith(name):
            return problem("timeout_over_limit" if "exceeds" in message else "timeout_invalid", name)
    return problem("invalid")


def preset_problem_codes(preset: AgentPreset, limits: AgentLimits) -> list[dict[str, str]]:
    """``validate_preset``'s problems as fixed codes and paths."""
    out: list[dict[str, str]] = []
    for item in (_core_problem(m, preset) for m in preset_problems(preset, limits)):
        if item not in out:
            out.append(item)
    return out


@dataclass(frozen=True)
class DbPresets:
    """This process's reading of ``trend_agent_presets``.

    ``presets``: the valid web presets, in creation order (ids a configured preset takes and rows
    failing the current rules are left out). ``restricted_ids``: every row that is not a clean,
    valid, open preset -- its ``restricted`` column is set (or not a clean ``False``), it does not
    parse, or it fails the current limits -- keyed by the trusted id column. Fail closed: such a row
    still guards the jobs naming it. ``unavailable_ids``: valid presets whose provider was
    edited/disabled since the pin (kept for the run-time check, never offered or picked as a
    default). ``failed``: the read itself failed -- nothing from the table is trusted (see
    ``trend_agent.restricted_ref``)."""

    presets: dict[str, AgentPreset]
    default_id: str | None = None
    restricted_ids: frozenset[str] = field(default_factory=frozenset)
    unavailable_ids: frozenset[str] = field(default_factory=frozenset)
    failed: bool = False


EMPTY = DbPresets({})
FAILED = DbPresets({}, failed=True)


def row_mapping(row: TrendAgentPreset) -> dict[str, Any]:
    """The row as an ``AgentPreset.from_mapping`` input."""
    return {
        "id": row.id, "label": row.label, "enabled": row.enabled is True, "restricted": row.restricted is not False,
        "coordinator": row.coordinator, "roles": row.roles, "max_rounds": row.max_rounds,
        **{key: getattr(row, key) for key in _TIMEOUTS},
    }


def parse_row(row: TrendAgentPreset, limits: AgentLimits) -> tuple[AgentPreset | None, list[dict[str, str]]]:
    """The row's preset and what is wrong with it under ``limits`` (empty: usable). A row that
    cannot be parsed is ``(None, [invalid_shape])`` -- one broken row never breaks the others.
    The timestamp columns are NOT NULL, so one that reads back as ``None`` held an unreadable value
    (:class:`LenientDateTime`): the row is invalid too (a PUT rewrites them; DELETE still works)."""
    stamps = [problem("timestamp_invalid", name) for name in ("created_at", "updated_at")
              if getattr(row, name) is None]
    try:
        preset = AgentPreset.from_mapping(row_mapping(row))
        return preset, [*preset_problem_codes(preset, limits), *stamps]
    except Exception:  # noqa: BLE001 - any stored garbage is "invalid"; its text is not shown
        return None, [problem("invalid_shape"), *stamps]


def clean_open(row: TrendAgentPreset, preset: AgentPreset | None, problems: list[Any]) -> bool:
    """The row parses, passes the current rules and is unrestricted -- anything else is guarded."""
    return (preset is not None and not problems and row.restricted is False
            and preset.restricted is False)


async def list_rows(db: AsyncSession) -> list[TrendAgentPreset]:
    return list((await db.execute(
        select(TrendAgentPreset).order_by(TrendAgentPreset.created_at, TrendAgentPreset.id)
        .execution_options(populate_existing=True)
    )).scalars().all())


async def get_row(db: AsyncSession, preset_id: str) -> TrendAgentPreset | None:
    """The row read fresh (never an identity-map copy loaded before the lock)."""
    return await db.get(TrendAgentPreset, preset_id, populate_existing=True)


async def provider_rows(db: AsyncSession, ids: Iterable[int]) -> dict[int, LlmProvider]:
    """The ``llm_providers`` rows read fresh from the database (``populate_existing``: an object
    this session loaded earlier is overwritten, never reused with stale values)."""
    wanted = sorted({i for i in ids if isinstance(i, int) and not isinstance(i, bool)})
    if not wanted:
        return {}
    rows = (await db.execute(
        select(LlmProvider).where(LlmProvider.id.in_(wanted)).execution_options(populate_existing=True)
    )).scalars().all()
    return {row.id: row for row in rows}


async def provider_state(db: AsyncSession, preset: AgentPreset) -> tuple[str | None, list[dict[str, str]]]:
    """``(status, problems)`` of ``preset``'s provider references, read fresh: ``invalid`` when a
    row cannot back a claude seat, ``provider_changed`` when one was edited since the pin, else
    ``(None, [])``."""
    from app.services import trend_agent  # trend_agent imports this module lazily too

    rows = await provider_rows(db, preset.provider_ids)
    problems = []
    for path, seat in seat_paths(preset):
        if seat.kind == "claude" and (code := provider_problem(rows.get(seat.provider_id))) is not None:
            problems.append(problem(code, path))
    if problems:
        return "invalid", problems
    try:
        check_providers(preset, await trend_agent._providers(db, preset))
    except ProviderMismatch:
        return "provider_changed", [problem("provider_changed")]
    except ConfigurationError:
        return "invalid", [problem("provider_unavailable")]
    return None, []


def seat_paths(preset: AgentPreset) -> list[tuple[str, AgentSeat]]:
    out = [("coordinator", preset.coordinator)]
    out += [(f"roles[{i}].agent", r.agent) for i, r in enumerate(preset.roles) if r.agent is not None]
    return out


async def load_db_presets(db: AsyncSession, config_ids: Collection[str], limits: AgentLimits) -> DbPresets:
    presets: dict[str, AgentPreset] = {}
    restricted: set[str] = set()
    unavailable: set[str] = set()
    default_id = None
    for row in await list_rows(db):
        key = str(row.id)
        if key in config_ids:
            continue  # the configured preset is the one every entry sees (and guards with)
        try:
            preset, problems = parse_row(row, limits)
            if not clean_open(row, preset, problems):
                restricted.add(key)
            if preset is None or problems:
                continue
            presets[key] = preset
        except Exception:  # noqa: BLE001 - one odd row is guarded and left out, never the whole read
            restricted.add(key)
            continue
        if (await provider_state(db, preset))[0] is not None:
            unavailable.add(key)
        if row.is_default is True:
            default_id = key
    return DbPresets(presets, default_id, frozenset(restricted), frozenset(unavailable))


# ---- drafts (save / validate) -----------------------------------------------------------------


def provider_problem(row: LlmProvider | None) -> str | None:
    """Why ``row`` cannot back a claude seat (a problem code), or ``None``."""
    if row is None:
        return "provider_missing"
    if not row.enabled:
        return "provider_disabled"
    if row.protocol != "anthropic":
        return "provider_protocol"
    try:
        key = decrypt(row.api_key)
    except Exception:  # noqa: BLE001 - an undecryptable key is no key; the cause is not shown
        key = ""
    return "provider_no_key" if not key else None


#: How long a confirmation token from ``/agents/validate`` stays valid.
PIN_TTL_S = 600
_TOKEN = re.compile(r"[0-9a-f]{32}")


def _pin_mac(expires: int, preset_id: Any, seat: str, provider_id: int, base_url: Any, model: Any) -> str:
    message = f"{expires}\n{preset_id}\n{seat}\n{provider_id}\n{base_url or ''}\n{model or ''}".encode()
    secret = str(get_settings().jwt_secret).encode()
    return hmac.new(secret, b"trend-agent-pin\n" + message, hashlib.sha256).hexdigest()[:24]


def pin_token(preset_id: Any, seat: str, provider_id: int, base_url: Any, model: Any,
              *, now: float | None = None) -> str:
    """The confirmation token of one claude seat's snapshot: 32 lowercase hex characters -- its
    expiry (unix seconds, 8 hex) and a keyed digest binding the preset id, the seat, the provider id
    and the ``base_url``/``model`` it would pin. Never the key: rotating only the provider's key does
    not invalidate a token."""
    expires = int(now if now is not None else time.time()) + PIN_TTL_S
    return f"{expires:08x}" + _pin_mac(expires, preset_id, seat, provider_id, base_url, model)


def pin_matches(token: str, preset_id: Any, seat: str, provider_id: int, base_url: Any, model: Any) -> bool:
    """``token`` (already format-checked) was issued for exactly this snapshot and has not expired."""
    expires = int(token[:8], 16)
    if expires < time.time():
        return False
    expected = _pin_mac(expires, preset_id, seat, provider_id, base_url, model)
    return hmac.compare_digest(token[8:].encode("ascii"), expected.encode("ascii"))


@dataclass
class Draft:
    """A create/update body parsed into the preset it would store."""

    preset: AgentPreset | None
    problems: list[dict[str, str]]
    #: Each claude seat's snapshot as it would be pinned now: ``seat`` (``coordinator`` /
    #: ``role:<index>``), ``provider_id``, ``base_url``, ``model`` and its confirmation ``token``.
    pins: list[dict[str, Any]] = field(default_factory=list)
    #: Seats whose confirmation no longer holds (provider changed or unusable, token expired): 409.
    stale: list[str] = field(default_factory=list)
    #: A token that is not 32 hex characters (422).
    bad_token: bool = False
    #: Jobs naming the preset when the draft would disable it (save: 409 listing them).
    jobs: list[Any] = field(default_factory=list)


async def _pin_seat(db: AsyncSession, seat: Any, path: str, key: str, bind: str, preset_id: Any, draft: Draft,
                    *, require_pin: bool) -> Any:
    """The seat as stored: a client never sets ``base_url``; a claude seat's ``base_url``/``model``
    are copied from its provider row, read fresh (the pin). ``pin`` (the confirmation token of
    ``/agents/validate``) is only compared, never stored."""
    if not isinstance(seat, Mapping):
        return seat  # from_mapping names the problem
    token = seat.get("pin")
    out = {k: v for k, v in seat.items() if k not in ("base_url", "pin")}
    if out.get("kind") != "claude":
        if out.get("model") in ("", None):
            out.pop("model", None)
        return out
    out.pop("model", None)
    pid = out.get("provider_id")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
        return out  # validate_preset: a claude agent needs `provider_id`
    if require_pin and token not in (None, "") and not (isinstance(token, str) and _TOKEN.fullmatch(token)):
        draft.bad_token = True
        draft.problems.append(problem("pin_format", path))
        return out
    row = (await provider_rows(db, [pid])).get(pid)
    if (code := provider_problem(row)) is not None:
        if require_pin and token:
            draft.stale.append(path)  # confirmed, then disabled/deleted/re-protocolled/key removed
        else:
            draft.problems.append(problem(code, path))
        return out
    assert row is not None
    draft.pins.append({"seat": key, "provider_id": pid, "base_url": row.base_url, "model": row.model,
                       "token": pin_token(preset_id, bind, pid, row.base_url, row.model)})
    if require_pin:
        if not token:
            draft.problems.append(problem("pin_missing", path))
        elif not pin_matches(token, preset_id, bind, pid, row.base_url, row.model):
            draft.stale.append(path)
    return out | {"base_url": row.base_url, "model": row.model}


async def draft_preset(
    db: AsyncSession, body: Any, limits: AgentLimits, *, preset_id: str | None = None, require_pins: bool = False,
) -> Draft:
    """Parse a create/update body into the preset it would store, and every problem with it
    (``validate_preset`` against ``limits``, the id rule, the provider references). ``require_pins``
    (a save): every claude seat must carry the confirmation token its snapshot had at validation."""
    if not isinstance(body, Mapping):
        return Draft(None, [problem("body_not_object")])
    data = dict(body)
    draft = Draft(None, [])
    if preset_id is not None:
        if data.get("id", preset_id) != preset_id:
            draft.problems.append(problem("id_immutable", "id"))
        data["id"] = preset_id
    if set(data) - EDITABLE_KEYS:
        return Draft(None, [problem("unknown_field")])
    if not isinstance(data.get("id"), str) or not DB_ID.fullmatch(data["id"]):
        draft.problems.append(problem("id_invalid", "id"))
    if data.get("restricted") is None:
        data.pop("restricted", None)  # unset: restricted iff two or more members
    bound_id = data.get("id") if isinstance(data.get("id"), str) else ""
    data["coordinator"] = await _pin_seat(db, data.get("coordinator"), "coordinator", "coordinator", "coordinator",
                                          bound_id, draft, require_pin=require_pins)
    roles = data.get("roles")
    if isinstance(roles, list):
        pinned = []
        for i, role in enumerate(roles):
            if isinstance(role, Mapping):
                name = role.get("name")
                bind = f"role:{name}" if isinstance(name, str) else f"role#{i}"
                agent = await _pin_seat(db, role.get("agent"), f"roles[{i}].agent", f"role:{i}", bind, bound_id,
                                        draft, require_pin=require_pins)
                role = {**role, "agent": agent}
                if role.get("label") in ("", None):
                    role.pop("label", None)
                if role.get("focus") in ("", None):
                    role.pop("focus", None)
            pinned.append(role)
        data["roles"] = pinned
    try:
        preset = AgentPreset.from_mapping(data)
    except Exception:  # noqa: BLE001 - its text may echo submitted values; only the code is shown
        draft.problems.append(problem("invalid_shape"))
        return draft
    checked = preset_problem_codes(preset, limits)
    flagged = {p["path"] for p in draft.problems} | set(draft.stale)
    # a seat whose provider is unusable/stale already explains its missing pin
    checked = [p for p in checked if not (p["code"] == "pin_incomplete" and p["path"] in flagged)]
    draft.preset = preset
    draft.problems.extend(checked)
    return draft


# ---- the one outbound shape ----------------------------------------------------------------------

_KINDS = ("claude", "copilot")


def _short(value: Any, cap: int = 100) -> str | None:
    return value[:cap] if isinstance(value, str) else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def safe_base_url(url: Any) -> str | None:
    """``url`` when it passes the pin rule (http(s), a host, no user info/query/fragment), else
    ``None`` -- an address carrying credentials or parameters is never echoed."""
    return url if base_url_problem(url) is None else None


def safe_model(model: Any) -> str | None:
    """A model name only when it is one (the seat rule), never arbitrary stored text."""
    return model if isinstance(model, str) and _MODEL.fullmatch(model) else None


def safe_seat(seat: Any) -> dict[str, Any] | None:
    if not isinstance(seat, Mapping) or seat.get("kind") not in _KINDS:
        return None
    out: dict[str, Any] = {"kind": seat["kind"]}
    if (model := safe_model(seat.get("model"))) is not None:
        out["model"] = model
    if (pid := _int(seat.get("provider_id"))) is not None:
        out["provider_id"] = pid
    if (url := safe_base_url(seat.get("base_url"))) is not None:
        out["base_url"] = url
    return out


def preset_mapping(preset: AgentPreset) -> dict[str, Any]:
    """A parsed preset in the stored (``from_mapping``) shape."""
    return {"id": preset.id, "label": preset.label, "enabled": preset.enabled,
            "restricted": preset.restricted, **seats_of(preset), "max_rounds": preset.max_rounds,
            **{key: getattr(preset, key) for key in _TIMEOUTS}}


def preset_dto(data: Mapping[str, Any], *, restricted: bool | None = None) -> dict[str, Any]:
    """The only preset shape sent to a client -- list rows (valid, invalid or unparsable), the
    created/updated preset, config presets: typed, bounded whitelisted fields (``None`` where the
    value is not of the expected type), safe addresses and model names; never stored JSON verbatim,
    an exception text or a key. ``restricted`` overrides the flag (an unclean row shows guarded)."""
    roles = data.get("roles") if isinstance(data.get("roles"), list) else []
    return {
        "id": _short(data.get("id"), 32) or "", "label": _short(data.get("label")) or "",
        "enabled": data.get("enabled") is True,
        "restricted": restricted if restricted is not None else data.get("restricted") is True,
        "members": len(roles), "coordinator": safe_seat(data.get("coordinator")),
        "roles": [{"name": _short(r.get("name"), 32) or "", "label": _short(r.get("label")) or "",
                   "focus": _short(r.get("focus"), 2000) or "", "agent": safe_seat(r.get("agent"))}
                  for r in roles if isinstance(r, Mapping)],
        "max_rounds": _int(data.get("max_rounds")), **{key: _num(data.get(key)) for key in _TIMEOUTS},
    }


def pin_dto(pin: Mapping[str, Any]) -> dict[str, Any]:
    return {"seat": _short(pin.get("seat"), 32), "provider_id": _int(pin.get("provider_id")),
            "base_url": safe_base_url(pin.get("base_url")), "model": safe_model(pin.get("model")),
            "token": pin.get("token")}


def _seat_out(seat: AgentSeat) -> dict[str, Any]:
    return {k: v for k, v in (("kind", seat.kind), ("model", seat.model), ("provider_id", seat.provider_id),
                              ("base_url", seat.base_url)) if v is not None}


def seats_of(preset: AgentPreset) -> dict[str, Any]:
    """The stored ``coordinator``/``roles`` of ``preset`` (default role label/focus filled in).
    Storage only -- a client gets :func:`preset_dto`."""
    return {
        "coordinator": _seat_out(preset.coordinator),
        "roles": [{"name": r.name, "label": r.label, "focus": r.focus,
                   "agent": _seat_out(r.agent) if r.agent is not None else None} for r in preset.roles],
    }


def apply(row: TrendAgentPreset, preset: AgentPreset, *, by: str | None) -> None:
    now = utcnow()
    row.label, row.enabled, row.restricted = preset.label, preset.enabled, bool(preset.restricted)
    seats = seats_of(preset)
    row.coordinator, row.roles = seats["coordinator"], seats["roles"]
    row.max_rounds = preset.max_rounds
    for key in _TIMEOUTS:
        setattr(row, key, float(getattr(preset, key)))
    if row.created_at is None:
        row.created_at = now
    row.updated_at, row.updated_by = now, by


async def set_default(db: AsyncSession, row: TrendAgentPreset | None, *, by: str | None) -> None:
    """Make ``row`` the only default (``None``: no default); the caller commits (under the lock)."""
    await db.execute(update(TrendAgentPreset).where(TrendAgentPreset.is_default.is_(True))
                     .values(is_default=False).execution_options(synchronize_session=False))
    if row is not None:
        await db.flush()
        await db.refresh(row)
        row.is_default = True
        row.updated_at, row.updated_by = utcnow(), by


async def jobs_using(db: AsyncSession, preset_id: str) -> list[ScheduledJob]:
    """Scheduled jobs whose params name ``preset_id`` explicitly (enabled or not)."""
    rows = (await db.execute(
        select(ScheduledJob).where(ScheduledJob.job_name == AGENT_JOB).order_by(ScheduledJob.id)
        .execution_options(populate_existing=True)
    )).scalars().all()
    return [job for job in rows if preset_id_of(job.job_name, job.params) == preset_id]
