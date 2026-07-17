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
  parts.push(frequencyLabel)
  return parts.join(" ")
}