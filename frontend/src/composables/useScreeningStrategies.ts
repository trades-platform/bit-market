import type { Component } from "vue"
import TrendStreakPanel from "../components/screening/TrendStreakPanel.vue"
import MaProximityPanel from "../components/screening/MaProximityPanel.vue"

export interface ScreeningStrategy {
  /** URL/localStorage id, e.g. ``trend`` / ``ma_proximity``. */
  id: string
  /** Dropdown label shown to the user. */
  label: string
  /** Short description of what the strategy screens. */
  description: string
  /** Panel component rendered when this strategy is active. */
  component: Component
}

/**
 * Source of truth for the screening hub. Adding a new precomputed screening
 * strategy is a single entry here plus its panel component — the hub shell and
 * dropdown render from this list with no further edits.
 */
export const screeningStrategies: ScreeningStrategy[] = [
  {
    id: "trend",
    label: "趋势连续",
    description: "基于 trend_streak_scan 的多周期趋势连续天数。正值=连续位于均线上方(涨),负值=连续位于下方(跌)。",
    component: TrendStreakPanel,
  },
  {
    id: "ma_proximity",
    label: "MA 靠近",
    description: "基于 ma_proximity_scan 的价格与 MA20/MA60 偏离度、收敛 bar 数与角度,筛选缓慢贴近均线的标的。",
    component: MaProximityPanel,
  },
]

const STORAGE_KEY = "screening_strategy"
const DEFAULT_ID = "trend"

function findById(id: string | undefined | null): ScreeningStrategy | undefined {
  if (!id) return undefined
  return screeningStrategies.find((strategy) => strategy.id === id)
}

/**
 * Resolve the active strategy id with the fallback chain:
 * explicit id (query param) → persisted localStorage → default (`trend`).
 * Always returns a registered id, so an unknown value degrades safely.
 */
export function resolveStrategyId(id?: string | null): string {
  return findById(id)?.id ?? findById(localStorage.getItem(STORAGE_KEY))?.id ?? DEFAULT_ID
}

export function getStrategy(id: string): ScreeningStrategy {
  return findById(id) ?? screeningStrategies[0]
}

/** Persist the user's chosen strategy so a return visit resumes it. */
export function rememberStrategy(id: string): void {
  localStorage.setItem(STORAGE_KEY, id)
}
