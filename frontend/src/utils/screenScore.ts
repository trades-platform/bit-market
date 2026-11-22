import type { ScreenerParamSpec } from "../api/screening"

export type ScreenSortDirection = "asc" | "desc"

export function effectiveScreenParams(
  raw: Record<string, unknown>,
  specs: ScreenerParamSpec[],
): Record<string, unknown> {
  const params: Record<string, unknown> = {}
  for (const spec of specs) {
    let value = raw[spec.name]
    if (value === "" || value === null || value === undefined) value = spec.default
    if (value === "" || value === null || value === undefined) continue
    if ((spec.type === "int" || spec.type === "float") && typeof value === "string") {
      const numeric = Number(value)
      if (Number.isFinite(numeric)) value = numeric
    }
    params[spec.name] = value
  }
  return params
}

export function displayScreenScore(
  screener: string,
  params: Record<string, unknown>,
  score: number,
): number {
  return screener === "swing" && params.direction === "fall" ? -Math.abs(score) : score
}

export function defaultScreenSortDirection(
  screener: string,
  params: Record<string, unknown>,
): ScreenSortDirection {
  return screener === "swing" && params.direction === "fall" ? "asc" : "desc"
}

export function compareScreenScores(
  screener: string,
  params: Record<string, unknown>,
  left: number,
  right: number,
  direction: ScreenSortDirection,
): number {
  const leftDisplay = displayScreenScore(screener, params, left)
  const rightDisplay = displayScreenScore(screener, params, right)
  return direction === "desc" ? rightDisplay - leftDisplay : leftDisplay - rightDisplay
}

export function screenColumnLabel(
  screener: string,
  params: Record<string, unknown>,
  enumParts: string[],
  frequencyLabel: string,
): string {
  const parts = [...enumParts]
  if (screener === "swing" && typeof params.days === "number") {
    parts.push(`${params.days}天`)
  }
  // A dual-slope cell shows both windows ("主值 / 滤值"), so the header
  // names them in that order.
  if (screener === "dual_slope_gate") {
    if (typeof params.n_primary === "number") parts.push(`主${params.n_primary}`)
    if (typeof params.n_secondary === "number") parts.push(`滤${params.n_secondary}`)
  }
  if (screener === "rsrs_momentum" && typeof params.n === "number") {
    parts.push(typeof params.z_window === "number" ? `N${params.n}/M${params.z_window}` : `N${params.n}`)
  }
  parts.push(frequencyLabel)
  return parts.join(" ")
}

/**
 * The second number a dual_slope_gate cell appends after its ranking score —
 * the secondary (filter) window's score from the hit snapshot. Any other
 * screener, or a hit without the snapshot field, renders the score alone.
 */
export function screenSecondaryValue(
  screener: string,
  params: Record<string, unknown>,
  snapshot: Record<string, unknown> | undefined,
): number | undefined {
  if (screener !== "dual_slope_gate") return undefined
  const n = params.n_secondary
  if (typeof n !== "number") return undefined
  const value = snapshot?.[`log_slope_${n}`]
  return typeof value === "number" ? value : undefined
}
