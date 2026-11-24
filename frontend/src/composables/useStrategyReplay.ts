import { computed, ref, shallowRef, watch, type Ref } from "vue"
import {
  type ReplayView,
  type StrategyRun,
  type StrategyRunDetail,
  getStrategyHistory,
  getStrategyRun,
  listStrategyRuns,
  strategyErrorMessage,
} from "../api/strategies"
import { windowReplay } from "../utils/replayWindow"
import type { StrategyTab } from "../utils/strategyRoutes"

const RUN_PAGE = 20

/** A loaded history window; `view` null = the strategy has no stored days. */
interface WindowSlot {
  view: ReplayView | null
  /** The view holds every stored day, so it starts at the strategy's first day. */
  complete: boolean
}

const windowKey = (days: number | null): string => (days === null ? "all" : String(days))

/**
 * The stored daily history and the run history of one strategy, fetched per tab on demand.
 *
 * - 持仓 (`positions`) shows the last day only: it reuses any window already loaded (they all end
 *   at the same day) and otherwise fetches `days=1` into its own `latest` slot. That slot is never
 *   shown on 净值/评分, so it cannot pass for a window (it says nothing about `replayComplete`).
 * - 净值/评分 (`nav`/`scores`) share one window per `days` (a window fetches one day more than it
 *   shows, to learn whether earlier history exists: see `windowReplay`), cached until the next
 *   reset, so switching between them or back to a loaded window costs no request.
 * - 运行记录 (`runs`) is fetched only while its tab is shown; a reset elsewhere marks it stale.
 *
 * A reset (another strategy, `refresh()`) drops every cached slot and reloads the current tab's
 * data. Each slot discards responses from before the last reset (`epoch`), and the run list has
 * its own generation, so a slow response can neither show the previous strategy's data nor clear
 * a newer request's loading/error state. Run details are fetched once per run and kept for the
 * strategy's lifetime: a stored run never changes (only failed fetches are forgotten, to be retried).
 */
export function useStrategyReplay(
  strategyId: Ref<number | null>,
  activeTab: Ref<StrategyTab>,
  days: Ref<number | null>,
) {
  const windows = shallowRef<ReadonlyMap<string, WindowSlot>>(new Map())
  const windowLoading = shallowRef<ReadonlySet<string>>(new Set())
  const windowErrors = shallowRef<ReadonlyMap<string, string>>(new Map())
  /** The last stored day (`days=1`); undefined = not loaded, null = no stored days. */
  const latest = shallowRef<ReplayView | null | undefined>(undefined)
  const latestLoading = shallowRef(false)
  const latestError = shallowRef("")
  const runs = ref<StrategyRun[]>([])
  const nextBefore = shallowRef<number | null>(null)
  const runsLoading = shallowRef(false)
  const runsError = shallowRef("")
  /** The run list must be (re)fetched the next time its tab is shown. */
  let runsStale = true
  const details = ref<Record<number, StrategyRunDetail>>({})
  const detailErrors = ref<Record<number, string>>({})
  const pendingDetails = new Set<number>()
  // Bumped by every reset: history responses from an older epoch are dropped.
  let epoch = 0
  let runsGeneration = 0
  // Bumped only when the strategy changes: details belong to one strategy.
  let detailGeneration = 0

  function withEntry<K, V>(map: ReadonlyMap<K, V>, key: K, value: V | undefined): ReadonlyMap<K, V> {
    const next = new Map(map)
    if (value === undefined) next.delete(key)
    else next.set(key, value)
    return next
  }

  function withMember<T>(set: ReadonlySet<T>, value: T, present: boolean): ReadonlySet<T> {
    const next = new Set(set)
    if (present) next.add(value)
    else next.delete(value)
    return next
  }

  async function loadWindow(limit: number | null): Promise<void> {
    const id = strategyId.value
    const key = windowKey(limit)
    if (id === null || windows.value.has(key) || windowLoading.value.has(key)) return
    const current = epoch
    windowLoading.value = withMember(windowLoading.value, key, true)
    windowErrors.value = withEntry(windowErrors.value, key, undefined)
    try {
      const view = await getStrategyHistory(id, limit === null ? undefined : limit + 1)
      if (current !== epoch) return
      const windowed = view === null ? null : windowReplay(view, limit)
      windows.value = withEntry(windows.value, key, {
        view: windowed?.view ?? null,
        complete: windowed?.complete ?? false,
      })
    } catch (err) {
      if (current === epoch)
        windowErrors.value = withEntry(windowErrors.value, key, strategyErrorMessage(err, "加载每日状态失败"))
    } finally {
      if (current === epoch) windowLoading.value = withMember(windowLoading.value, key, false)
    }
  }

  async function loadLatest(): Promise<void> {
    const id = strategyId.value
    if (id === null || latest.value !== undefined || latestLoading.value) return
    const current = epoch
    latestLoading.value = true
    latestError.value = ""
    try {
      const view = await getStrategyHistory(id, 1)
      if (current === epoch) latest.value = view
    } catch (err) {
      if (current === epoch) latestError.value = strategyErrorMessage(err, "加载每日状态失败")
    } finally {
      if (current === epoch) latestLoading.value = false
    }
  }

  /** Any loaded window: every one ends at the last stored day, all 持仓 needs. */
  const anyWindow = computed(() => windows.value.values().next().value as WindowSlot | undefined)

  /** Fetch what the current tab shows, unless it is cached or already on its way. */
  async function ensure(): Promise<void> {
    if (strategyId.value === null) return
    const tab = activeTab.value
    if (tab === "runs") {
      if (runsStale) await loadRuns()
    } else if (tab === "positions") {
      if (!anyWindow.value) await loadLatest()
    } else {
      await loadWindow(days.value)
    }
  }

  /** Drop every cached history slot (and mark the run list stale), then reload the current tab. */
  function reset(): Promise<void> {
    epoch++
    windows.value = new Map()
    windowLoading.value = new Set()
    windowErrors.value = new Map()
    latest.value = undefined
    latestLoading.value = false
    latestError.value = ""
    runsStale = true
    return ensure()
  }

  async function loadRuns(more = false): Promise<void> {
    const id = strategyId.value
    const generation = more ? runsGeneration : ++runsGeneration
    if (!more) {
      runs.value = []
      nextBefore.value = null
      detailErrors.value = {}
    }
    runsError.value = ""
    if (id === null) return
    if (!more) runsStale = false
    runsLoading.value = true
    try {
      const page = await listStrategyRuns(id, { limit: RUN_PAGE, before: more ? nextBefore.value : null })
      if (generation !== runsGeneration || id !== strategyId.value) return
      runs.value = more ? [...runs.value, ...page.runs] : page.runs
      nextBefore.value = page.next_before
    } catch (err) {
      if (generation === runsGeneration) {
        runsError.value = strategyErrorMessage(err, "加载运行记录失败")
        // Showing the tab again retries a failed first page.
        if (!more) runsStale = true
      }
    } finally {
      if (generation === runsGeneration) runsLoading.value = false
    }
  }

  /** Fetch a run's stored detail the first time it is expanded. */
  async function loadDetail(runId: number): Promise<void> {
    const id = strategyId.value
    if (id === null || details.value[runId] || pendingDetails.has(runId)) return
    const generation = detailGeneration
    pendingDetails.add(runId)
    try {
      const detail = await getStrategyRun(id, runId)
      if (generation === detailGeneration) details.value[runId] = detail
    } catch (err) {
      if (generation === detailGeneration) detailErrors.value[runId] = strategyErrorMessage(err, "加载运行详情失败")
    } finally {
      pendingDetails.delete(runId)
    }
  }

  /** Reload: drops the cached history and re-reads what the current tab shows. */
  function refresh(): Promise<void> {
    return reset()
  }

  watch(
    strategyId,
    () => {
      detailGeneration++
      details.value = {}
      detailErrors.value = {}
      pendingDetails.clear()
      // Another strategy's runs must not show while this one's load.
      runsGeneration++
      runs.value = []
      nextBefore.value = null
      runsLoading.value = false
      runsError.value = ""
      void reset()
    },
    { immediate: true },
  )
  watch([activeTab, days], () => void ensure())

  /** The slot the current tab reads; 持仓 prefers a loaded window over its own `latest` slot. */
  const slot = computed<WindowSlot | undefined>(() => {
    const tab = activeTab.value
    if (tab === "runs") return undefined
    if (tab === "positions") {
      if (anyWindow.value) return { view: anyWindow.value.view, complete: false }
      return latest.value === undefined ? undefined : { view: latest.value, complete: false }
    }
    return windows.value.get(windowKey(days.value))
  })

  return {
    replay: computed(() => slot.value?.view ?? null),
    // 持仓 never reads the `days` window's state: a window still loading (or failed) for 净值/评分
    // must not cover positions already shown from another window.
    replayLoading: computed(() => {
      if (activeTab.value === "runs") return false
      if (activeTab.value === "positions") return !anyWindow.value && latestLoading.value
      return windowLoading.value.has(windowKey(days.value))
    }),
    replayError: computed(() => {
      if (activeTab.value === "runs") return ""
      if (activeTab.value === "positions") return anyWindow.value ? "" : latestError.value
      return windowErrors.value.get(windowKey(days.value)) ?? ""
    }),
    /** The strategy has no stored days yet (never run since creation or the last reset). */
    replayEmpty: computed(() => slot.value !== undefined && slot.value.view === null),
    /** The shown window holds the whole stored history (never true on 持仓, which needs only the last day). */
    replayComplete: computed(() => slot.value?.complete ?? false),
    runs: computed(() => runs.value),
    hasMoreRuns: computed(() => nextBefore.value !== null),
    runsLoading: computed(() => runsLoading.value),
    runsError: computed(() => runsError.value),
    details: computed(() => details.value),
    detailErrors: computed(() => detailErrors.value),
    refresh,
    loadMoreRuns: () => loadRuns(true),
    loadDetail,
  }
}

export type StrategyReplay = ReturnType<typeof useStrategyReplay>
