/** Date/time helpers for backend timestamps.
 *
 * The backend serialises naive UTC timestamps with no timezone suffix (e.g.
 * `2026-06-20T08:05:56`). `new Date()` parses such tz-less strings as *local*
 * time, which would display/compare them ~8h off for a UTC+8 viewer. These
 * helpers treat a tz-less value as UTC while leaving values that already carry
 * a `Z` or numeric offset untouched.
 */

/** Parse a backend timestamp, treating a tz-less value as UTC. */
export function parseBackendDate(value: string): Date {
  const hasTz = /[zZ]$|[+-]\d{2}:?\d{2}$/.test(value)
  return new Date(hasTz ? value : `${value}Z`)
}

/** Format a backend timestamp in the viewer's local timezone (date + time). */
export function formatLocalDateTime(value: string | null, fallback = "—"): string {
  if (!value) return fallback
  const d = parseBackendDate(value)
  return Number.isNaN(d.getTime()) ? value : d.toLocaleString()
}
