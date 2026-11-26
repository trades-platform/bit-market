import client from "./client"
import { type InstrumentType } from "./instruments"
import { type JobHitField } from "./scheduledJobs"

/**
 * One instrument an alert matched.
 *
 * `code` is the only field every job records. `type` and `name` were added
 * later, so alerts recorded before then omit them. Everything else is
 * job-specific and is read through the field descriptions in the alert view.
 */
export interface InstrumentTarget {
  code: string
  type?: InstrumentType | ""
  name?: string
  frequency?: string
  /** The data domain the job read the bars from; null/absent = default routing. */
  market?: string | null
  [key: string]: unknown
}

/**
 * A cash row (strategy alerts: 目标现金 / 实际现金). Rendered in the table with its declared
 * fields, but never a chart link, never on the chart wall, and never counted as an instrument.
 */
export interface CashTarget {
  code: string
  type: "cash"
  name?: string
  frequency?: string
  [key: string]: unknown
}

export type AlertTarget = InstrumentTarget | CashTarget

export function isCashTarget(t: AlertTarget): t is CashTarget {
  return t.type === "cash"
}

/**
 * A job's payload comes in two shapes: a universe scan aggregates its hits under
 * `matched`, while a single-instrument job returns the hit flat. Both carry the
 * job identity, copied in by the `db` channel so the alert stays readable after
 * its job row is gone.
 */
export interface AlertPayload {
  job_name?: string
  job_display_name?: string
  matched?: AlertTarget[]
  scanned?: number
  matched_count?: number
  /** A payload's own one-line summary (strategy alerts), used instead of the generated one. */
  headline?: string
  /** Conventions and caveats listed when the alert is expanded. */
  notes?: string[]
  /** Set on strategy alerts; the strategy may since have been deleted. */
  strategy_id?: number
  [key: string]: unknown
}

export interface Alert {
  id: number
  job_id: number | null
  job_name: string | null
  job_display_name: string | null
  created_at: string
  read_at: string | null
  payload: AlertPayload
}

/** The matched instruments of either payload shape, as one list. */
export function alertTargets(payload: AlertPayload): AlertTarget[] {
  if (Array.isArray(payload.matched)) return payload.matched
  return typeof payload.code === "string" ? [payload as AlertTarget] : []
}

/** The targets that are instruments (chartable, wall-able): every target but cash rows. */
export function instrumentTargets(payload: AlertPayload): InstrumentTarget[] {
  return alertTargets(payload).filter((t): t is InstrumentTarget => !isCashTarget(t))
}

/**
 * The frequency the alert was evaluated at, or `undefined`.
 *
 * Every member of one run shares a frequency, so it belongs on the alert rather
 * than on each target. Returns nothing when the targets disagree or none record
 * one, rather than picking arbitrarily.
 */
export function alertFrequency(payload: AlertPayload): string | undefined {
  const values = new Set(
    alertTargets(payload)
      .map((t) => t.frequency)
      .filter((f): f is string => typeof f === "string" && f !== ""),
  )
  return values.size === 1 ? [...values][0] : undefined
}

export interface AlertTaskOption {
  job_name: string | null
  job_display_name: string
}

export interface AlertJobTypeMeta {
  name: string
  label: string
  alerting: boolean
  hit_fields: JobHitField[]
}

export interface AlertFilterOptions {
  job_names: string[]
  tasks: AlertTaskOption[]
  frequencies: string[]
  job_types: AlertJobTypeMeta[]
  strategy_ids: number[]
}

export interface ListAlertsParams {
  unreadOnly?: boolean
  start?: string
  end?: string
  jobName?: string
  jobDisplayName?: string
  frequency?: string
  q?: string
  limit?: number
  offset?: number
}

export interface PollAlertsResult {
  notModified: boolean
  alerts: Alert[]
  etag: string | null
}

export async function pollAlerts(
  params?: ListAlertsParams & { ifNoneMatch?: string },
): Promise<PollAlertsResult> {
  const res = await client.get<Alert[]>("/alerts", {
    params: {
      unread_only: params?.unreadOnly ?? false,
      start: params?.start || undefined,
      end: params?.end || undefined,
      job_name: params?.jobName || undefined,
      job_display_name: params?.jobDisplayName || undefined,
      frequency: params?.frequency || undefined,
      q: params?.q?.trim() || undefined,
      limit: params?.limit ?? 50,
      offset: params?.offset ?? 0,
    },
    headers: params?.ifNoneMatch ? { "If-None-Match": params.ifNoneMatch } : undefined,
    validateStatus: (s) => s === 200 || s === 304,
  })
  const etag = typeof res.headers?.etag === "string" ? res.headers.etag : null
  if (res.status === 304) {
    return { notModified: true, alerts: [], etag }
  }
  return { notModified: false, alerts: res.data, etag }
}

export async function listAlerts(params?: ListAlertsParams): Promise<Alert[]> {
  const res = await pollAlerts(params)
  return res.alerts
}

export async function getAlertFilterOptions(): Promise<AlertFilterOptions> {
  const { data } = await client.get<AlertFilterOptions>("/alerts/filter-options")
  return data
}

export async function unreadAlertCount(): Promise<number> {
  const { data } = await client.get<{ count: number }>("/alerts/unread-count")
  return data.count
}

export async function markAlertRead(id: number): Promise<Alert> {
  const { data } = await client.post<Alert>(`/alerts/${id}/read`)
  return data
}

export async function markAllAlertsRead(): Promise<number> {
  const { data } = await client.post<{ updated: number }>("/alerts/read-all")
  return data.updated
}

export async function clearReadAlerts(): Promise<number> {
  const { data } = await client.post<{ updated: number }>("/alerts/clear-read")
  return data.updated
}

export async function deleteAlert(id: number): Promise<void> {
  await client.delete(`/alerts/${id}`)
}

export async function batchDeleteAlerts(ids: number[]): Promise<number> {
  const { data } = await client.post<{ deleted: number }>("/alerts/batch-delete", { ids })
  return data.deleted
}
