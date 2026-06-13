// Shared K-line interval definitions. Kept in one place so the chart modal and
// the preferences store validate against the same source of truth.

export interface IntervalDef {
  label: string
  value: string
  start: string
}

export const ALL_INTERVALS: IntervalDef[] = [
  { label: "1分", value: "1m", start: "-5d" },
  { label: "5分", value: "5m", start: "-1M" },
  { label: "15分", value: "15m", start: "-2M" },
  { label: "30分", value: "30m", start: "-3M" },
  { label: "60分", value: "60m", start: "-6M" },
  { label: "120分", value: "2h", start: "-1y" },
  { label: "日K", value: "1d", start: "-1y" },
  { label: "周K", value: "1w", start: "-3y" },
  { label: "月K", value: "1M", start: "-10y" },
]

/** Supported interval values, used to validate persisted preferences. */
export const INTERVAL_VALUES: string[] = ALL_INTERVALS.map((iv) => iv.value)
