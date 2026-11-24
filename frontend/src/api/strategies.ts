import client from "./client"
import type { InstrumentType } from "./instruments"
import type { JobHitField } from "./scheduledJobs"

/** A managed momentum strategy (design D9/D12). Timestamps are naive UTC; dates are market dates. */

/** `preset`: the preset's default pool (the default when no pool is given); `pool`: a strategy pool. */
export type PoolKind = "preset" | "pool"
export type FillPrice = "close" | "open"
export type AlertMode = "every" | "on_orders"
export type RunTrigger = "schedule" | "manual"
export type RunStatus = "ok" | "skipped" | "error"
export type AlertStatus = "not_requested" | "dispatching" | "sent" | "partial" | "failed"
export type OrderStatus = "pending" | "filled" | "partial" | "rejected"

export interface PoolEntry {
  type: InstrumentType
  code: string
}

/** A pool entry with its display name (`null` when none is known); names are never stored. */
export interface PoolEntryName extends PoolEntry {
  name: string | null
  /** `unavailable`: the lookup was busy/timed out/failed (ask again later), unlike `not_found`;
   *  `invalid`: the code itself is blank or too long. Absent from older servers. */
  status?: "ok" | "not_found" | "unavailable" | "invalid"
}

export interface StrategyTriggerParams {
  time?: string
  days?: string
  tz?: string
  [key: string]: unknown
}

export interface StrategyAlertParams {
  email_config?: string
  email_to?: string | string[]
}

/** Every editable field of a strategy definition. */
export interface StrategyDefinition {
  name: string
  /** Optional operator label (trimmed, ≤64 code points); null = uncategorised. Never resets the account. */
  category: string | null
  preset: string
  pool_kind: PoolKind
  pool_id: number | null
  start_date: string
  initial_capital: number
  commission_rate: number
  min_commission: number
  slippage_rate: number
  lot_size: number
  fill_price: FillPrice
  /** "close" or a cutoff "HH:MM". */
  signal_time: string
  trigger_kind: "fixed_time"
  trigger_params: StrategyTriggerParams
  alert_enabled: boolean
  alert_mode: AlertMode
  channels: string[]
  alert_params: StrategyAlertParams
  enabled: boolean
}

export interface StrategyRunSummary {
  id: number
  trigger: RunTrigger
  status: RunStatus
  error: string | null
  as_of: string | null
  signal_basis: string | null
  nav: number | null
  finished_at: string | null
  alert_status: AlertStatus
}

export interface Strategy extends StrategyDefinition {
  id: number
  run_requested_at: string | null
  last_run_at: string | null
  created_by: number | null
  created_at: string | null
  updated_at: string | null
  pool_name: string | null
  /** Member count of the strategy pool (null for a preset pool). */
  pool_size: number | null
  pool_missing: boolean
  last_run: StrategyRunSummary | null
  returns: StrategyReturns
}

/**
 * The list's returns, by the 净值 tab's rules (valid NAVs only, NAV 1.0 before the first day):
 * `day` is the latest stored day (`day_as_of`) against the one before it; `month` is the current
 * market month (`month_period`, YYYY-MM) so far, null while that month has no stored day.
 */
export interface StrategyReturns {
  day: number | null
  day_as_of: string | null
  day_is_today: boolean
  month: number | null
  month_period: string
}

export interface PresetRole {
  /** "primary" / "secondary"; a blend preset adds its other components (e.g. "efficiency"). */
  name: string
  label: string
  scorer: string
  n: number
  params: Record<string, unknown>
  /** null when the role has no lower bound (a blend component that only ranks). */
  minimum: number | null
  /** null when the role has no upper cap. */
  maximum: number | null
  /** Blend components only: "rank" enters the combined z-sum score with `weight`, "filter" only gates. */
  kind?: "rank" | "filter"
  weight?: number
}

export interface StrategyPreset {
  key: string
  label: string
  help: string
  top_k: number
  hold: { min_hold: number; force_sell_rank: number }
  history: number
  roles: PresetRole[]
  /** Display-only preset family key and its label (one of `StrategyMeta.preset_families`). */
  family: string
  family_label: string
  /** The default pool in source order (the tie-break order); names from the catalog where known. */
  pool: { type: InstrumentType; code: string; name: string }[]
}

export interface PresetFamily {
  key: string
  label: string
}

export interface StrategyMeta {
  presets: StrategyPreset[]
  /** Families in display order, only those with at least one preset. */
  preset_families: PresetFamily[]
  trigger_kinds: string[]
  channels: string[]
  defaults: Partial<StrategyDefinition>
  alert_presentation: { job_name: string; hit_fields: JobHitField[] }
}

/** One code's row for the latest decision (presentation.code_rows). */
export interface StrategyCodeRow {
  code: string
  type: string
  name: string
  frequency: string
  action: string
  order_side: string | null
  order_shares: number | null
  /** Display text of the 下单 column, e.g. `卖出 400股`. */
  order_desc: string | null
  order_value: number | null
  order_amount: number | null
  order_fee: number | null
  order_price: number | null
  order_status: OrderStatus | null
  order_status_text: string | null
  order_requested_shares: number | null
  order_filled_shares: number | null
  order_reasons: string[] | null
  order_estimated: boolean | null
  estimate_status: OrderStatus | null
  estimate_side: string | null
  estimate_shares: number | null
  estimate_price: number | null
  estimate_amount: number | null
  estimate_fee: number | null
  estimate_reasons: string[] | null
  target_weight_pct: number | null
  actual_weight_pct: number | null
  shares: number
  average_cost: number | null
  price: number | null
  value: number | null
  rank: number | null
  score: number | null
  primary_raw: number | null
  secondary_raw: number | null
  primary_gate: string | null
  secondary_gate: string | null
  gate_note: string
  /** In the target book (absent on runs stored before this flag existed). */
  target?: boolean
  held: boolean
  protected: boolean
  age: number | null
}

export interface StrategyOrderRecord {
  order_id: number
  code: string
  side: string | null
  target_weight: number
  status: OrderStatus
  requested_shares: number | null
  filled_shares: number
  reasons: string[]
  price: number | null
  amount: number | null
  fee: number | null
  estimated: boolean
  estimate: {
    status: OrderStatus
    side: string | null
    shares: number
    reasons: string[]
    price: number | null
    amount: number | null
    fee: number | null
  } | null
}

export interface StrategyTrade {
  trade_id: number
  order_id: number
  bar: number
  date: string
  code: string
  side: string
  shares: number
  raw_price: number
  fill_price: number
  notional: number
  slippage_cost: number
  commission: number
}

/** The stored run JSON (display only). Absent keys on error/skipped runs. */
export interface StrategyRunResult {
  config: Record<string, unknown>
  pool: { type: string; code: string; name: string; market: string | null }[]
  trigger: RunTrigger
  reason?: string | null
  as_of?: string
  signal_basis?: string
  late?: boolean
  today?: {
    date: string
    boundary: string
    bars: Record<string, Record<string, unknown>>
    stale: Record<string, string | null>
    suspended: string[]
    rereads: number
  } | null
  target?: { members: string[]; weights: Record<string, number>; cash_weight: number }
  positions?: StrategyCodeRow[]
  orders?: StrategyOrderRecord[]
  trades?: StrategyTrade[]
  codes?: StrategyCodeRow[]
  /** The roles scored (each code row carries `<role>_raw` / `<role>_gate`); absent on older runs. */
  roles?: string[]
  role_labels?: Record<string, string>
  cash?: number
  portfolio_value?: number
  nav?: number
  headline?: string
  notes?: string[]
}

export interface StrategyRun {
  id: number
  strategy_id: number
  trigger: RunTrigger
  served_request_at: string | null
  started_at: string | null
  finished_at: string | null
  duration_ms: number | null
  status: RunStatus
  error: string | null
  as_of: string | null
  signal_basis: string | null
  late: boolean | null
  outcome: string | null
  portfolio_value: number | null
  nav: number | null
  cash: number | null
  target_cash_weight: number | null
  actual_cash_weight: number | null
  order_count: number | null
  alert_status: AlertStatus
  alert_channels: Record<string, string>
  /** bootstrap (full replay) / advance (resumed from the stored account) / preview (stored nothing). */
  run_kind: "bootstrap" | "advance" | "preview" | null
  days_committed: number | null
  committed_through: string | null
  /** List responses only. */
  headline?: string | null
}

export interface StrategyRunDetail extends StrategyRun {
  result: StrategyRunResult
}

export interface StrategyRunPage {
  runs: StrategyRun[]
  next_before: number | null
}

/** Per-code daily series of the replay; every array is aligned with `ReplayView.dates`. */
export interface ReplayCodeSeries {
  shares: number[]
  /** Per share incl. buy fees (4 decimals), while held. */
  average_cost: (number | null)[]
  actual_weight: (number | null)[]
  target_weight: (number | null)[]
  score: (number | null)[]
  rank: (number | null)[]
  eligible: boolean[]
  target: boolean[]
  protected: boolean[]
  held: boolean[]
  /** `<role>_raw` / `<role>_gate` per preset role. */
  [roleSeries: string]: (number | string | boolean | null)[]
}

export interface ReplayView {
  strategy_id: number
  as_of: string
  signal_basis: string
  synthesized_last_day: boolean
  cutoff: string | null
  late: boolean
  conventions: string[]
  dates: string[]
  nav: number[]
  portfolio_value: number[]
  cash: number[]
  target_cash_weight: number[]
  actual_cash_weight: number[]
  codes: string[]
  members: { type: string; code: string; name: string; market: string | null }[]
  roles: string[]
  series: Record<string, ReplayCodeSeries>
  trades: StrategyTrade[]
  summary: {
    headline: string
    notes: string[]
    positions: StrategyCodeRow[]
    rows: StrategyCodeRow[]
    cash: number
    portfolio_value: number
    nav: number
    outcome: string
    late_start: string[]
  }
}

export async function getStrategyMeta(): Promise<StrategyMeta> {
  const { data } = await client.get<StrategyMeta>("/strategies/meta")
  return data
}

export async function listStrategies(): Promise<Strategy[]> {
  const { data } = await client.get<Strategy[]>("/strategies")
  return data
}

export async function getStrategy(id: number): Promise<Strategy> {
  const { data } = await client.get<Strategy>(`/strategies/${id}`)
  return data
}

export async function createStrategy(payload: StrategyDefinition): Promise<Strategy> {
  const { data } = await client.post<Strategy>("/strategies", payload)
  return data
}

export async function updateStrategy(id: number, payload: Partial<StrategyDefinition>): Promise<Strategy> {
  const { data } = await client.put<Strategy>(`/strategies/${id}`, payload)
  return data
}

export async function deleteStrategy(id: number): Promise<void> {
  await client.delete(`/strategies/${id}`)
}

/** Ask the scheduler process to run the strategy now; returns the stored request stamp. */
export async function requestStrategyRun(id: number): Promise<string> {
  const { data } = await client.post<{ requested_at: string }>(`/strategies/${id}/run`)
  return data.requested_at
}

export async function listStrategyRuns(
  id: number,
  params: { limit?: number; before?: number | null; trigger?: RunTrigger } = {},
): Promise<StrategyRunPage> {
  const { data } = await client.get<StrategyRunPage>(`/strategies/${id}/runs`, {
    params: {
      limit: params.limit ?? 20,
      before: params.before ?? undefined,
      trigger: params.trigger,
    },
  })
  return data
}

export async function getStrategyRun(id: number, runId: number): Promise<StrategyRunDetail> {
  const { data } = await client.get<StrategyRunDetail>(`/strategies/${id}/runs/${runId}`)
  return data
}

/** The stored daily states (no market data fetched); `null` before the strategy's first run. */
export async function getStrategyHistory(id: number, days?: number): Promise<ReplayView | null> {
  const { data } = await client.get<ReplayView | null>(`/strategies/${id}/history`, { params: { days } })
  return data
}

/** A server validation message, or a generic fallback. */
export function strategyErrorMessage(err: unknown, fallback = "请求失败"): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  if (typeof detail === "string") return detail
  if (Array.isArray(detail)) return detail.map((d) => (d as { msg?: string }).msg ?? String(d)).join("; ")
  return err instanceof Error && err.message ? `${fallback}: ${err.message}` : fallback
}

/**
 * Display names for list-pool entries, in request order: the caller's own catalog name, else a
 * preset label, else the quote chain (bounded server-side). At most 200 entries per call.
 */
export async function resolvePoolNames(entries: PoolEntry[], signal?: AbortSignal): Promise<PoolEntryName[]> {
  const { data } = await client.post<{ entries: PoolEntryName[] }>(
    "/strategies/pool-names",
    { entries: entries.map(({ type, code }) => ({ type, code })) },
    { signal },
  )
  return data.entries
}
