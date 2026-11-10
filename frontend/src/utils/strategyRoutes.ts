/** Routes of the 策略 admin pages: the detail page's id/tab parsing, links to it, and the legacy `?id=` redirect. */

import type { LocationQuery, LocationQueryValue, RouteLocationNormalized, RouteLocationRaw } from "vue-router"

export const STRATEGY_TABS = [
  { key: "positions", label: "持仓与订单" },
  { key: "nav", label: "净值曲线" },
  { key: "scores", label: "每日评分" },
  { key: "runs", label: "运行记录" },
] as const

export type StrategyTab = (typeof STRATEGY_TABS)[number]["key"]

export const DEFAULT_STRATEGY_TAB: StrategyTab = "positions"

function first(value: LocationQueryValue | LocationQueryValue[] | string | string[] | undefined): string | null {
  const v = Array.isArray(value) ? value[0] : value
  return typeof v === "string" ? v : null
}

/** A positive integer id (a route param or query value), else null. */
export function parseId(raw: LocationQueryValue | LocationQueryValue[] | string | string[] | undefined): number | null {
  const text = first(raw)
  if (text === null || !/^\d+$/.test(text)) return null
  const id = Number(text)
  return Number.isSafeInteger(id) && id > 0 ? id : null
}

/** The `?tab=` value; anything unknown falls back to the default tab. */
export function parseStrategyTab(raw: LocationQueryValue | LocationQueryValue[] | undefined): StrategyTab {
  const text = first(raw)
  return STRATEGY_TABS.find((t) => t.key === text)?.key ?? DEFAULT_STRATEGY_TAB
}

/**
 * A run-now request stamp (`?req=`): the API's naive `isoformat()` text, kept verbatim so its
 * microseconds survive (it is compared as text, never through `Date`). It must name a real calendar
 * date and time of day (no 2026-02-30, no 24:00); anything else is null.
 */
export function parseStamp(raw: LocationQueryValue | LocationQueryValue[] | undefined): string | null {
  const text = first(raw)
  const m = text === null ? null : /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d{1,6})?Z?$/i.exec(text)
  if (!m) return null
  const [year, month, day, hour, minute, second] = m.slice(1, 7).map(Number)
  const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate()
  const valid =
    month >= 1 && month <= 12 && day >= 1 && day <= daysInMonth && hour <= 23 && minute <= 59 && second <= 59
  return valid ? text : null
}

/**
 * The detail page of a strategy, optionally on a tab, highlighting a run (`run`), or following the
 * run-now request stamped `req` until a manual run serves it (even if served before the page loads).
 */
export function strategyDetailRoute(
  id: number,
  options: { tab?: StrategyTab; run?: number | null; req?: string | null } = {},
): RouteLocationRaw {
  const query: Record<string, string> = {}
  if (options.tab) query.tab = options.tab
  if (options.run) query.run = String(options.run)
  if (options.req) query.req = options.req
  return { name: "admin-strategy-detail", params: { id: String(id) }, query }
}

/**
 * The list page used to select a strategy with `?id=` (still linked from older alerts and bookmarks):
 * send such a URL to the detail page, keeping any other query. A bad id just drops it.
 */
export function legacyStrategyRedirect(to: RouteLocationNormalized): RouteLocationRaw | undefined {
  if (!("id" in to.query)) return undefined
  const { id: raw, ...rest }: LocationQuery = to.query
  const id = parseId(raw)
  if (id === null) return { name: "admin-strategies", query: rest, hash: to.hash, replace: true }
  return { name: "admin-strategy-detail", params: { id: String(id) }, query: rest, hash: to.hash, replace: true }
}
