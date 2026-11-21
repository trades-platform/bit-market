// Pure helpers of the Agent 预设 tab (系统管理 → 趋势小结): status labels, the edit form <-> request
// body mapping and the client-side checks shown while typing. The server's /agents/validate stays
// the authority (validate_preset + provider checks); these only catch the obvious early.

import type {
  AgentKind,
  AgentLimitsOut,
  AgentPresetBody,
  AgentPresetFull,
  AgentPresetStatus,
  AgentSeatOut,
  AnthropicProvider,
  SeatPin,
} from "../api/trendAgents"

export const PRESET_STATUS_LABELS: Record<AgentPresetStatus, string> = {
  ok: "正常",
  provider_changed: "provider 已变更，需重新保存",
  invalid: "无效",
  disabled_by_limits: "总开关关闭",
}

export const PRESET_STATUS_TONES: Record<AgentPresetStatus, string> = {
  ok: "bg-green-50 text-green-700",
  provider_changed: "bg-amber-50 text-amber-800",
  invalid: "bg-red-50 text-red-700",
  disabled_by_limits: "bg-gray-100 text-gray-600",
}

export function presetStatusLabel(status: string): string {
  return Object.hasOwn(PRESET_STATUS_LABELS, status) ? PRESET_STATUS_LABELS[status as AgentPresetStatus] : status
}

export function presetStatusTone(status: string): string {
  return Object.hasOwn(PRESET_STATUS_TONES, status)
    ? PRESET_STATUS_TONES[status as AgentPresetStatus]
    : "bg-gray-100 text-gray-600"
}

export const SOURCE_LABELS: Record<string, string> = { config: "配置 (.env)", db: "网页" }

/** The built-in roles whose label/focus the server fills in when left blank. */
export const DEFAULT_ROLE_LABELS: Record<string, string> = {
  analyst: "分析员",
  trend: "趋势派",
  risk: "风控派",
  skeptic: "质疑者",
}

export const PRESET_ID_RE = /^[a-z][a-z0-9_-]{0,22}$/
export const ROLE_NAME_RE = /^[a-z][a-z0-9_-]{0,22}$/

export type RestrictedChoice = "auto" | "yes" | "no"

export interface SeatForm {
  kind: AgentKind
  /** claude: the llm_providers row; the server pins its base_url/model. */
  providerId: number | ""
  /** copilot only (optional). */
  model: string
  /** claude: the snapshot the stored preset has pinned ("model @ base_url"), "" when new. */
  pinned: string
}

export interface RoleForm {
  name: string
  label: string
  focus: string
  seat: SeatForm
}

export interface PresetForm {
  id: string
  label: string
  enabled: boolean
  restricted: RestrictedChoice
  coordinator: SeatForm
  roles: RoleForm[]
  max_rounds: number
  turn_timeout: number
  total_timeout: number
  summary_timeout: number
  start_timeout: number
}

export function emptySeat(kind: AgentKind = "claude"): SeatForm {
  return { kind, providerId: "", model: "", pinned: "" }
}

/** A new single-agent preset with the single-agent defaults (one short round). */
export function emptyPresetForm(): PresetForm {
  return {
    id: "",
    label: "",
    enabled: true,
    restricted: "auto",
    coordinator: emptySeat(),
    roles: [{ name: "analyst", label: "", focus: "", seat: emptySeat() }],
    max_rounds: 1,
    turn_timeout: 120,
    total_timeout: 300,
    summary_timeout: 120,
    start_timeout: 60,
  }
}

function text(value: unknown): string {
  return typeof value === "string" ? value : ""
}

function num(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback
}

/** "model @ base_url" of a pinned snapshot; an address the server withheld shows as hidden. */
export function snapshotText(model: unknown, baseUrl: unknown): string {
  const m = text(model)
  const url = text(baseUrl)
  if (!m && !url) return ""
  return `${m || "?"} @ ${url || "（地址不显示）"}`
}

function seatForm(seat: AgentSeatOut | null | undefined): SeatForm {
  if (!seat || typeof seat !== "object") return emptySeat()
  const kind: AgentKind = seat.kind === "copilot" ? "copilot" : "claude"
  const pid = seat.provider_id
  return {
    kind,
    providerId: kind === "claude" && typeof pid === "number" && Number.isInteger(pid) ? pid : "",
    model: kind === "copilot" ? text(seat.model) : "",
    pinned: kind === "claude" ? snapshotText(seat.model, seat.base_url) : "",
  }
}

/** The edit form of a listed preset; tolerates the null/odd fields of an invalid row. */
export function presetToForm(p: AgentPresetFull): PresetForm {
  const base = emptyPresetForm()
  const roles = (Array.isArray(p.roles) ? p.roles : [])
    .filter((r) => r !== null && typeof r === "object")
    .map((r) => ({ name: text(r.name), label: text(r.label), focus: text(r.focus), seat: seatForm(r.agent) }))
  const members = typeof p.members === "number" ? p.members : roles.length
  return {
    id: text(p.id),
    label: text(p.label),
    enabled: p.enabled === true,
    restricted: p.restricted === (members >= 2) ? "auto" : p.restricted ? "yes" : "no",
    coordinator: seatForm(p.coordinator),
    roles: roles.length > 0 ? roles : base.roles,
    max_rounds: num(p.max_rounds, base.max_rounds),
    turn_timeout: num(p.turn_timeout, base.turn_timeout),
    total_timeout: num(p.total_timeout, base.total_timeout),
    summary_timeout: num(p.summary_timeout, base.summary_timeout),
    start_timeout: num(p.start_timeout, base.start_timeout),
  }
}

/** The form's state: never an id as a sentinel (a preset may be called "new"). */
export type EditState = { mode: "create" } | { mode: "edit"; id: string } | { mode: "view"; id: string }

/** The pin key of a seat, as /agents/validate names it. */
export function seatKey(index: number | null): string {
  return index === null ? "coordinator" : `role:${index}`
}

function seatBody(seat: SeatForm, pin: string | undefined): AgentPresetBody["coordinator"] {
  if (seat.kind === "claude") {
    if (seat.providerId === "") return { kind: "claude" }
    return pin ? { kind: "claude", provider_id: seat.providerId, pin } : { kind: "claude", provider_id: seat.providerId }
  }
  const model = seat.model.trim()
  return model ? { kind: "copilot", model } : { kind: "copilot" }
}

/** The request body; blank role label/focus are left out (a built-in role gets its own). `pins`
 * (a save): the confirmed tokens, attached to the seats they were issued for. */
export function formToBody(form: PresetForm, pins: readonly SeatPin[] = []): AgentPresetBody {
  const pin = (key: string) => pins.find((x) => x.seat === key)?.token
  return {
    id: form.id.trim(),
    label: form.label.trim(),
    enabled: form.enabled,
    restricted: form.restricted === "auto" ? null : form.restricted === "yes",
    coordinator: seatBody(form.coordinator, pin(seatKey(null))),
    roles: form.roles.map((r, i) => ({
      name: r.name.trim(),
      ...(r.label.trim() ? { label: r.label.trim() } : {}),
      ...(r.focus.trim() ? { focus: r.focus.trim() } : {}),
      agent: seatBody(r.seat, pin(seatKey(i))),
    })),
    max_rounds: Number(form.max_rounds),
    turn_timeout: Number(form.turn_timeout),
    total_timeout: Number(form.total_timeout),
    summary_timeout: Number(form.summary_timeout),
    start_timeout: Number(form.start_timeout),
  }
}

/** Whether the saved preset will be restricted (two or more members default to restricted). */
export function effectiveRestricted(form: PresetForm): boolean {
  return form.restricted === "auto" ? form.roles.length >= 2 : form.restricted === "yes"
}

/** The hint shown for a multi-member preset left at the default. */
export function restrictedHint(form: PresetForm): string {
  if (form.roles.length >= 2 && form.restricted === "auto") return "成员数 ≥ 2：默认受限，仅 agent 管理员可用"
  if (effectiveRestricted(form)) return "受限：仅 agent 管理员可用"
  return ""
}

/** The snapshot a claude seat will pin (shown read-only next to the provider select). */
export function seatSnapshot(seat: SeatForm, providers: readonly AnthropicProvider[]): string {
  if (seat.kind !== "claude" || seat.providerId === "") return ""
  const p = providers.find((x) => x.id === seat.providerId)
  return p && !p.problem ? snapshotText(p.model, p.base_url) : ""
}

/** The label of the disabled "current value" option when the seat's provider is gone or no longer
 * usable (otherwise the select would silently show 请选择); null when the provider is selectable. */
export function unavailableProviderOption(seat: SeatForm, providers: readonly AnthropicProvider[]): string | null {
  if (seat.kind !== "claude" || seat.providerId === "") return null
  const p = providers.find((x) => x.id === seat.providerId)
  if (p && !p.problem) return null
  const name = p ? p.name : `#${seat.providerId}`
  return `${name}（当前值，不可用）${seat.pinned ? ` · 已固定 ${seat.pinned}` : ""}`
}

/** What a confirmed save would pin for one seat ("" before validation). */
export function pinText(pins: readonly SeatPin[], key: string): string {
  const p = pins.find((x) => x.seat === key)
  return p ? snapshotText(p.model, p.base_url) : ""
}

export interface RowActions {
  edit: boolean
  view: boolean
  toggleDefault: boolean
  toggleEnabled: boolean
  remove: boolean
}

/** Row buttons: a web row shadowed by a .env preset (conflict) may only be deleted or have its
 * default cleared; a config preset is view-only. */
export function rowActions(p: Pick<AgentPresetFull, "source" | "conflict" | "is_default">): RowActions {
  if (p.source !== "db") return { edit: false, view: true, toggleDefault: false, toggleEnabled: false, remove: false }
  if (p.conflict) return { edit: false, view: false, toggleDefault: p.is_default, toggleEnabled: false, remove: true }
  return { edit: true, view: false, toggleDefault: true, toggleEnabled: true, remove: true }
}

/** The two defaults: an admin's own (may be restricted) and what jobs / unspecified requests get. */
export function defaultLines(adminDefault: string | null, jobDefault: string | null): string[] {
  const out = [`任务 / 未指定时的默认：${jobDefault ?? "（无可用不受限预设，使用规则文本）"}`]
  if (adminDefault !== jobDefault) {
    out.push(`管理员自己请求时的默认：${adminDefault ?? "（无）"}（受限默认仅对 agent 管理员生效，任务不使用）`)
  }
  return out
}

function seatProblems(where: string, seat: SeatForm, limits: AgentLimitsOut | null,
                      providers: readonly AnthropicProvider[]): string[] {
  const out: string[] = []
  if (limits && !limits.allowed_kinds.includes(seat.kind)) out.push(`${where}：不允许的类型 ${seat.kind}`)
  if (seat.kind === "claude") {
    if (seat.providerId === "") out.push(`${where}：claude 需要选择 provider`)
    else {
      const p = providers.find((x) => x.id === seat.providerId)
      if (!p) out.push(`${where}：provider 不存在`)
      else if (p.problem) out.push(`${where}：provider ${p.name} ${p.problem}`)
    }
  }
  return out
}

function limitProblem(name: string, value: number, cap: number | undefined): string | null {
  if (!Number.isFinite(value) || value <= 0) return `${name} 须为正数`
  if (cap !== undefined && value > cap) return `${name}=${value} 超过上限 ${cap}`
  return null
}

/** Client-side problems (empty: send it to /agents/validate). `creating` checks the id rule. */
export function presetFormProblems(form: PresetForm, limits: AgentLimitsOut | null,
                                   providers: readonly AnthropicProvider[], creating: boolean): string[] {
  const out: string[] = []
  if (creating && !PRESET_ID_RE.test(form.id.trim())) out.push("id 须为小写字母开头，仅含 a-z 0-9 _ -，最长 23 位")
  if (!form.label.trim()) out.push("名称不能为空")
  out.push(...seatProblems("协调者", form.coordinator, limits, providers))
  if (form.roles.length === 0) out.push("至少需要一个成员")
  if (limits && form.roles.length > limits.max_roles) out.push(`成员数 ${form.roles.length} 超过上限 ${limits.max_roles}`)
  const names = new Set<string>()
  form.roles.forEach((r, i) => {
    const name = r.name.trim()
    const where = `成员 ${name || i + 1}`
    if (!ROLE_NAME_RE.test(name) || name === "coordinator") out.push(`${where}：角色名须为小写字母开头，且不能是 coordinator`)
    else if (names.has(name)) out.push(`${where}：角色名重复`)
    names.add(name)
    if (!Object.hasOwn(DEFAULT_ROLE_LABELS, name) && (!r.label.trim() || !r.focus.trim())) {
      out.push(`${where}：自定义角色需填写名称与职责`)
    }
    out.push(...seatProblems(where, r.seat, limits, providers))
  })
  if (!Number.isInteger(Number(form.max_rounds))) out.push("轮数须为整数")
  for (const [name, value, cap] of [
    ["轮数", Number(form.max_rounds), limits?.max_rounds],
    ["单轮超时", Number(form.turn_timeout), limits?.max_turn_timeout],
    ["总超时", Number(form.total_timeout), limits?.max_total_timeout],
    ["摘要超时", Number(form.summary_timeout), limits?.max_summary_timeout],
    ["启动超时", Number(form.start_timeout), limits?.max_start_timeout],
  ] as const) {
    const p = limitProblem(name, value, cap)
    if (p) out.push(p)
  }
  return out
}

/** One server problem as display text ("message（path）"); anything malformed shows a fixed text. */
export function problemText(problem: unknown): string {
  if (typeof problem === "string") return problem
  if (problem && typeof problem === "object") {
    const { message, path } = problem as { message?: unknown; path?: unknown }
    if (typeof message === "string" && message) {
      return typeof path === "string" && path ? `${message}（${path}）` : message
    }
  }
  return "配置无效"
}

/** The problems of a row/response as display texts (a non-list counts as none). */
export function problemTexts(problems: unknown): string[] {
  return Array.isArray(problems) ? problems.map(problemText) : []
}

/**
 * Run one write under `lock` and keep it held until `reload` (the authoritative list) has
 * finished as well -- also after a failed write -- so no further write starts from rows the
 * server has already changed. `stale` is raised before the write and only an authoritative list
 * read that succeeds lowers it (the caller's load does): a failed reload leaves the rows
 * read-only until a retry succeeds. `false`: a write was already in flight, nothing was run.
 */
export async function runLocked(
  lock: { value: boolean },
  write: () => Promise<void>,
  reload: () => Promise<void>,
  stale?: { value: boolean },
): Promise<boolean> {
  if (lock.value) return false
  lock.value = true
  if (stale) stale.value = true
  try {
    try {
      await write()
    } finally {
      await reload()
    }
  } finally {
    lock.value = false
  }
  return true
}
