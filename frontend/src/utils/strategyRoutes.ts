/** Routes of the 策略 admin pages: the detail page's id/tab parsing, links to it, and the legacy `?id=` redirect. */

import type { LocationQuery, LocationQueryValue, RouteLocationNormalized, RouteLocationRaw } from "vue-router"

export const STRATEGY_TABS = [
  { key: "nav", label: "净值曲线" },
  { key: "scores", label: "每日评分" },
  { key: "positions", label: "持仓与订单" },
  { key: "runs", label: "运行记录" },
] as const

export type StrategyTab = (typeof STRATEGY_TABS)[number]["key"]

export const DEFAULT_STRATEGY_TAB: StrategyTab = "nav"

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

/** The detail page of a strategy, optionally on a tab and highlighting a run. */
export function strategyDetailRoute(id: number, options: { tab?: StrategyTab; run?: number | null } = {}): RouteLocationRaw {
  const query: Record<string, string> = {}
  if (options.tab) query.tab = options.tab
  if (options.run) query.run = String(options.run)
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
