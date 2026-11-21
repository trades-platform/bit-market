import client from "./client"

// /trend-insight/agents: trend agent presets. Agent admins get the full listing (both sources,
// statuses, read-only limits, the anthropic providers a claude seat may use); anyone else only
// the summaries of the presets they may use (`admin: false`). Keys are never sent.

export type AgentKind = "claude" | "copilot"
export type AgentPresetStatus = "ok" | "provider_changed" | "invalid" | "disabled_by_limits"

export interface AgentSeatOut {
  kind: AgentKind
  model?: string
  provider_id?: number
  /** The pinned address (claude); absent when unsafe to show (an invalid row). */
  base_url?: string
}

export interface AgentRoleOut {
  name: string
  label: string
  focus: string
  agent: AgentSeatOut | null
}

// An invalid (unparsable) web row is sent as typed safe fields: a seat may be null and a number
// field null; the UI must tolerate both.

export interface AgentLimitsOut {
  enabled: boolean
  max_roles: number
  max_rounds: number
  max_turn_timeout: number
  max_total_timeout: number
  max_summary_timeout: number
  max_start_timeout: number
  max_concurrent: number
  max_prompt_bytes: number
  max_job_discussions: number
  job_slot_wait_s: number
  max_user_inflight: number
  allowed_kinds: string[]
}

/** One problem: a fixed code, the field path it concerns ("" = the whole preset) and its text. */
export interface AgentProblem {
  code: string
  path: string
  message: string
}

export interface AgentPresetFull {
  id: string
  label: string
  source: "config" | "db"
  enabled: boolean
  restricted: boolean
  is_default: boolean
  conflict: boolean
  members: number
  status: AgentPresetStatus
  problems: AgentProblem[]
  jobs: { id: number; name: string }[]
  coordinator: AgentSeatOut | null
  roles: AgentRoleOut[] | null
  max_rounds: number | null
  turn_timeout: number | null
  total_timeout: number | null
  summary_timeout: number | null
  start_timeout: number | null
  created_at: string | null
  updated_at: string | null
  updated_by: string | null
}

export interface AnthropicProvider {
  id: number
  name: string
  /** null when the address carries user info / a query (never shown). */
  base_url: string | null
  /** null when the stored value is not a model name. */
  model: string | null
  enabled: boolean
  /** Why it cannot back a claude seat, or null. */
  problem: string | null
}

export interface AgentPresetSummary {
  id: string
  label: string
  restricted: boolean
  members: number
}

export type AgentPresetListing =
  | { admin: false; presets: AgentPresetSummary[] }
  | {
      admin: true
      presets: AgentPresetFull[]
      limits: AgentLimitsOut
      /** The default for this admin (a restricted default applies to admins only). */
      default_agent_id: string | null
      /** The default a job / an unspecified non-admin request gets (unrestricted presets only). */
      job_default_agent_id: string | null
      providers: AnthropicProvider[]
    }

export interface AgentSeatIn {
  kind: AgentKind
  model?: string
  provider_id?: number
  /** The confirmation token /agents/validate returned for this seat's snapshot. */
  pin?: string
}

export interface AgentPresetBody {
  id: string
  label: string
  enabled: boolean
  restricted: boolean | null
  coordinator: AgentSeatIn
  roles: { name: string; label?: string; focus?: string; agent: AgentSeatIn }[]
  max_rounds: number
  turn_timeout: number
  total_timeout: number
  summary_timeout: number
  start_timeout: number
}

export type PresetMode = "create" | "update"

/** One claude seat's snapshot as it would be pinned now; `seat` is `coordinator` or `role:<i>`. */
export interface SeatPin {
  seat: string
  provider_id: number
  base_url: string | null
  model: string
  token: string
}

/** /agents/validate: `preset` (normalised) and `pins` only when `ok` (nothing is echoed otherwise). */
export interface AgentPresetCheck {
  ok: boolean
  problems: AgentProblem[]
  preset: Record<string, unknown> | null
  pins: SeatPin[]
}

const BASE = "/trend-insight/agents"

export async function listAgentPresets(): Promise<AgentPresetListing> {
  const { data } = await client.get<AgentPresetListing>(BASE)
  return data
}

export async function validateAgentPreset(mode: PresetMode, body: AgentPresetBody): Promise<AgentPresetCheck> {
  const { data } = await client.post<AgentPresetCheck>(`${BASE}/validate`, body, { params: { mode } })
  return data
}

export async function createAgentPreset(body: AgentPresetBody): Promise<AgentPresetFull> {
  const { data } = await client.post<AgentPresetFull>(BASE, body)
  return data
}

export async function updateAgentPreset(id: string, body: AgentPresetBody): Promise<AgentPresetFull> {
  const { data } = await client.put<AgentPresetFull>(`${BASE}/${encodeURIComponent(id)}`, body)
  return data
}

export async function deleteAgentPreset(id: string): Promise<void> {
  await client.delete(`${BASE}/${encodeURIComponent(id)}`)
}

export async function setDefaultAgentPreset(id: string, on: boolean): Promise<AgentPresetFull> {
  const url = `${BASE}/${encodeURIComponent(id)}/default`
  const { data } = on ? await client.post<AgentPresetFull>(url) : await client.delete<AgentPresetFull>(url)
  return data
}

export async function setAgentPresetEnabled(id: string, enabled: boolean): Promise<AgentPresetFull> {
  const { data } = await client.post<AgentPresetFull>(
    `${BASE}/${encodeURIComponent(id)}/${enabled ? "enable" : "disable"}`,
  )
  return data
}
