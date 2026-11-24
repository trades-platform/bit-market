import type { PresetFamily, Strategy, StrategyPreset } from "../api/strategies"
import type { StrategyPool } from "../api/strategyPools"

/**
 * The 策略 list filters and the editor's preset grouping (design D5/D6), all in the browser.
 * User values carry a prefix (`cat:` / `pool:`) so no category or pool can collide with a sentinel.
 */
export type CategoryFilter = "all" | "none" | `cat:${string}`
export type PoolFilter = "all" | "preset" | "missing" | `pool:${number}`
export type StatusFilter = "all" | "enabled" | "disabled"

export interface StrategyFilters {
  search: string
  category: CategoryFilter
  /** "" = every family. */
  family: string
  /** "" = every preset. */
  preset: string
  pool: PoolFilter
  status: StatusFilter
}

/** A click on a return column's header: ↓ high to low, then ↑ low to high, then the default order. */
export type SortField = "day" | "month"
export type StrategySort = { field: SortField; dir: "desc" | "asc" } | null

export interface FilterOption {
  value: string
  label: string
}

export interface PresetGroup {
  key: string
  label: string
  presets: StrategyPreset[]
}

const OTHER_FAMILY = { key: "", label: "其他" }

export function emptyFilters(): StrategyFilters {
  return { search: "", category: "all", family: "", preset: "", pool: "all", status: "all" }
}

export function isFiltered(f: StrategyFilters): boolean {
  const empty = emptyFilters()
  return (Object.keys(empty) as (keyof StrategyFilters)[]).some((k) =>
    k === "search" ? f.search.trim() !== "" : f[k] !== empty[k],
  )
}

/** The server's trim (Unicode whitespace + U+FEFF once control characters are refused); "" → null. */
export function normalizeCategory(value: string): string | null {
  return value.trim() || null
}

export function distinctCategories(list: readonly Strategy[]): string[] {
  const seen = new Set<string>()
  for (const s of list) if (s.category) seen.add(s.category)
  return [...seen].sort((a, b) => a.localeCompare(b, "zh-CN"))
}

export function presetFamily(presets: readonly StrategyPreset[], key: string): string | null {
  return presets.find((p) => p.key === key)?.family ?? null
}

/** Case-insensitive substring match; fields are joined by "\n" so a query never spans two of them. */
function matches(fields: readonly string[], query: string): boolean {
  const q = query.trim().toLowerCase()
  return !q || fields.join("\n").toLowerCase().includes(q)
}

/** 全部分类 / 未分类 verbatim, user categories as `分类：<值>`; a selected one that vanished stays, marked. */
export function categoryOptions(strategies: readonly Strategy[], selected: CategoryFilter): FilterOption[] {
  const options: FilterOption[] = [
    { value: "all", label: "全部分类" },
    { value: "none", label: "未分类" },
  ]
  const categories = distinctCategories(strategies)
  for (const c of categories) options.push({ value: `cat:${c}`, label: `分类：${c}` })
  if (selected.startsWith("cat:")) {
    const c = selected.slice(4)
    if (!categories.includes(c)) options.push({ value: selected, label: `分类：${c}（无匹配）` })
  }
  return options
}

/**
 * The preset choices for `family` ("" = all): with a family only its meta presets; without one also
 * stored keys meta does not know (shown as the key) and a selected key that vanished (marked).
 */
export function presetOptions(
  presets: readonly StrategyPreset[],
  strategies: readonly Strategy[],
  family: string,
  selected: string,
): { key: string; label: string }[] {
  if (family) return presets.filter((p) => p.family === family).map((p) => ({ key: p.key, label: p.label }))
  const options = presets.map((p) => ({ key: p.key, label: p.label }))
  const known = new Set(options.map((o) => o.key))
  for (const s of strategies) {
    if (!known.has(s.preset)) {
      known.add(s.preset)
      options.push({ key: s.preset, label: s.preset })
    }
  }
  if (selected && !known.has(selected)) options.push({ key: selected, label: `${selected}（无匹配）` })
  return options
}

/** 全部标的池 / 预设自带池 / each pool; 标的池已删除 only when some strategy needs it (or it is selected). */
export function poolOptions(
  pools: readonly StrategyPool[],
  strategies: readonly Strategy[],
  selected: PoolFilter,
): FilterOption[] {
  const options: FilterOption[] = [
    { value: "all", label: "全部标的池" },
    { value: "preset", label: "预设自带池" },
  ]
  for (const p of pools) options.push({ value: `pool:${p.id}`, label: p.name })
  if (selected.startsWith("pool:") && !options.some((o) => o.value === selected)) {
    options.push({ value: selected, label: `标的池 #${selected.slice(5)}（已不存在）` })
  }
  if (selected === "missing" || strategies.some((s) => s.pool_missing)) {
    options.push({ value: "missing", label: "标的池已删除" })
  }
  return options
}

function poolMatches(s: Strategy, pool: PoolFilter): boolean {
  if (pool === "all") return true
  if (pool === "preset") return s.pool_kind === "preset"
  if (pool === "missing") return s.pool_missing
  return s.pool_kind === "pool" && s.pool_id === Number(pool.slice(5)) && !s.pool_missing
}

/** The matching strategies, in their original order. */
export function filterStrategies(
  list: readonly Strategy[],
  f: StrategyFilters,
  presets: readonly StrategyPreset[],
): Strategy[] {
  const byKey = new Map(presets.map((p) => [p.key, p]))
  return list.filter((s) => {
    const preset = byKey.get(s.preset)
    if (f.category === "none" ? s.category !== null : f.category !== "all" && s.category !== f.category.slice(4)) {
      return false
    }
    if (f.family && preset?.family !== f.family) return false
    if (f.preset && s.preset !== f.preset) return false
    if (!poolMatches(s, f.pool)) return false
    if (f.status !== "all" && s.enabled !== (f.status === "enabled")) return false
    return matches(
      [s.name, s.category ?? "", preset?.label ?? "", s.preset, preset?.family_label ?? "", s.pool_name ?? ""],
      f.search,
    )
  })
}

export function nextSort(current: StrategySort, field: SortField): StrategySort {
  if (current?.field !== field) return { field, dir: "desc" }
  return current.dir === "desc" ? { field, dir: "asc" } : null
}

/**
 * `list` by the sorted return (null = ids ascending). Strategies without that return come last in
 * either direction; equal values (and the ones without) keep ids ascending.
 */
export function sortStrategies(list: readonly Strategy[], sort: StrategySort): Strategy[] {
  if (!sort) return [...list].sort((a, b) => a.id - b.id)
  const value = (s: Strategy): number | null => {
    const v = s.returns?.[sort.field]
    return typeof v === "number" && Number.isFinite(v) ? v : null
  }
  const sign = sort.dir === "desc" ? -1 : 1
  return [...list].sort((a, b) => {
    const va = value(a)
    const vb = value(b)
    if (va === null || vb === null) return va === vb ? a.id - b.id : va === null ? 1 : -1
    return va === vb ? a.id - b.id : sign * (va - vb)
  })
}

/** The editor's preset list: grouped in `families` order (unknown families last, as 其他), empty groups dropped. */
export function groupPresets(
  presets: readonly StrategyPreset[],
  families: readonly PresetFamily[],
  query: string,
  family: string,
): PresetGroup[] {
  const known = new Set(families.map((f) => f.key))
  const groups = [...families, OTHER_FAMILY].map((f) => ({ key: f.key, label: f.label, presets: [] as StrategyPreset[] }))
  for (const p of presets) {
    if (family && p.family !== family) continue
    if (!matches([p.label, p.key, p.help, p.family_label], query)) continue
    const group = known.has(p.family) ? groups.find((g) => g.key === p.family) : groups[groups.length - 1]
    group?.presets.push(p)
  }
  return groups.filter((g) => g.presets.length)
}
