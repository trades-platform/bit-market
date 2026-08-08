import client from "./client"
import { type InstrumentType } from "./instruments"

/**
 * One instrument an alert matched.
 *
 * `code` is the only field every job records. `type` and `name` were added
 * later, so alerts recorded before then omit them. Everything else is
 * job-specific and is read through the field descriptions in the alert view.
 */
export interface AlertTarget {
  code: string
  type?: InstrumentType | ""
  name?: string
  frequency?: string
  [key: string]: unknown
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

export async function listAlerts(params?: {
  unreadOnly?: boolean
  start?: string
  end?: string
  limit?: number
  offset?: number
}): Promise<Alert[]> {
  const { data } = await client.get<Alert[]>("/alerts", {
    params: {
      unread_only: params?.unreadOnly ?? false,
      start: params?.start || undefined,
      end: params?.end || undefined,
      limit: params?.limit ?? 50,
      offset: params?.offset ?? 0,
    },
  })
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
