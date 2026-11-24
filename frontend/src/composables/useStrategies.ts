import { computed, onScopeDispose, ref, shallowRef } from "vue"
import {
  type Strategy,
  type StrategyDefinition,
  type StrategyMeta,
  createStrategy,
  deleteStrategy,
  getStrategy,
  getStrategyMeta,
  listStrategies,
  listStrategyRuns,
  requestStrategyRun,
  strategyErrorMessage,
  updateStrategy,
} from "../api/strategies"

const POLL_MS = 5_000
const GIVE_UP_MS = 5 * 60_000

/** A run-now request being waited for. */
export interface RunNowState {
  strategyId: number
  requestedAt: string
  phase: "waiting" | "served" | "gave-up" | "failed"
  runId: number | null
  message: string
}

/**
 * Python `isoformat()` stamps sort lexicographically once the fraction is padded
 * (`…:05` vs `…:05.000123`), which keeps microsecond precision `Date` would drop.
 */
export function stampKey(value: string): string {
  const [base, fraction = ""] = value.replace(/[zZ]$/, "").split(".")
  return `${base}.${fraction.padEnd(6, "0")}`
}

/**
 * Strategy list, metadata and CRUD for the 策略 pages, plus run-now tracking.
 *
 * Run-now is asynchronous: the API stores a request stamp and the scheduler process serves it within
 * about a minute. The tab polls the newest *manual* run until its `served_request_at` reaches the
 * stamp — scheduled runs never carry one, so they cannot be mistaken for the requested run.
 *
 * The list page loads everything with `load`; a one-strategy page (the detail page) instead calls
 * `loadMeta` and `loadOne`, and passes `refreshServed` so a served run re-reads only its strategy.
 */
export function useStrategies(
  options: {
    /**
     * A run-now request was served (after `refreshServed`). `updatedAtChanged`: that re-read moved the
     * strategy's `updated_at` (a view that reloads its history on such a change has done so already).
     */
    onServed?: (strategyId: number, runId: number, updatedAtChanged: boolean) => void
    /** What to re-read once a run-now request is served (default: the whole list). */
    refreshServed?: (strategyId: number) => Promise<void>
  } = {},
) {
  const strategies = ref<Strategy[]>([])
  const meta = shallowRef<StrategyMeta | null>(null)
  const loading = shallowRef(false)
  const error = shallowRef("")
  const metaLoading = shallowRef(false)
  const metaError = shallowRef("")
  let metaPending: Promise<boolean> | null = null
  const runNow = ref<Record<number, RunNowState>>({})
  const timers = new Map<number, number>()

  const ids = computed(() => new Set(strategies.value.map((s) => s.id)))

  async function load(): Promise<void> {
    loading.value = true
    error.value = ""
    try {
      const [m, list] = await Promise.all([getStrategyMeta(), listStrategies()])
      meta.value = m
      strategies.value = list
    } catch (err) {
      error.value = strategyErrorMessage(err, "加载策略失败")
    } finally {
      loading.value = false
    }
  }

  /**
   * The metadata alone. Its own state (`metaLoading`/`metaError`), so a failure neither blocks nor
   * outlives a later success; callers while one is in flight share it (one `/meta` request).
   */
  function loadMeta(): Promise<boolean> {
    if (metaPending) return metaPending
    metaLoading.value = true
    metaError.value = ""
    metaPending = (async () => {
      try {
        meta.value = await getStrategyMeta()
        metaError.value = ""
        return true
      } catch (err) {
        metaError.value = strategyErrorMessage(err, "加载策略元数据失败")
        return false
      } finally {
        metaLoading.value = false
        metaPending = null
      }
    })()
    return metaPending
  }

  /** One strategy, merged into `strategies`; rethrows so the caller can tell a 404 from a failure. */
  async function loadOne(id: number): Promise<Strategy> {
    const row = await getStrategy(id)
    replace(row)
    return row
  }

  async function refreshList(): Promise<void> {
    try {
      strategies.value = await listStrategies()
    } catch (err) {
      error.value = strategyErrorMessage(err, "刷新策略列表失败")
    }
  }

  function replace(row: Strategy): void {
    const i = strategies.value.findIndex((s) => s.id === row.id)
    if (i >= 0) strategies.value.splice(i, 1, row)
    else strategies.value.push(row)
  }

  /** Create or update; rethrows so the form can show the server's field message. */
  async function save(definition: StrategyDefinition, id?: number): Promise<Strategy> {
    const row = id === undefined ? await createStrategy(definition) : await updateStrategy(id, definition)
    replace(row)
    return row
  }

  /** `report` routes the failure elsewhere (a dialog's own banner) instead of the shared `error`. */
  async function toggle(strategy: Strategy, report?: (message: string) => void): Promise<void> {
    const show = report ?? ((message: string) => (error.value = message))
    show("")
    try {
      replace(await updateStrategy(strategy.id, { enabled: !strategy.enabled }))
    } catch (err) {
      show(strategyErrorMessage(err, "切换启用状态失败"))
    }
  }

  async function remove(strategy: Strategy): Promise<boolean> {
    error.value = ""
    try {
      await deleteStrategy(strategy.id)
      strategies.value = strategies.value.filter((s) => s.id !== strategy.id)
      dismissRunNow(strategy.id)
      return true
    } catch (err) {
      error.value = strategyErrorMessage(err, "删除策略失败")
      return false
    }
  }

  // Each run-now tracking gets a generation; stopping (newer request, dismissal, deletion, unmount)
  // invalidates it. Every step re-checks after each await, so a late HTTP response can neither mark
  // a newer request served nor schedule a timer after the tracking was stopped.
  const generations = new Map<number, number>()
  let nextGeneration = 0
  let disposed = false

  function updatedAt(strategyId: number): string | null | undefined {
    return strategies.value.find((s) => s.id === strategyId)?.updated_at
  }

  function isCurrent(strategyId: number, generation: number): boolean {
    return !disposed && generations.get(strategyId) === generation
  }

  function stopTracking(strategyId: number): void {
    const timer = timers.get(strategyId)
    if (timer !== undefined) window.clearTimeout(timer)
    timers.delete(strategyId)
    generations.delete(strategyId)
  }

  function setState(strategyId: number, patch: Partial<RunNowState>): void {
    const current = runNow.value[strategyId]
    if (current) runNow.value[strategyId] = { ...current, ...patch }
  }

  function schedule(strategyId: number, generation: number, requestedAt: string, startedAt: number): void {
    if (!isCurrent(strategyId, generation)) return
    timers.set(
      strategyId,
      window.setTimeout(() => void poll(strategyId, generation, requestedAt, startedAt), POLL_MS),
    )
  }

  async function poll(strategyId: number, generation: number, requestedAt: string, startedAt: number): Promise<void> {
    if (!isCurrent(strategyId, generation)) return
    try {
      const page = await listStrategyRuns(strategyId, { trigger: "manual", limit: 1 })
      if (!isCurrent(strategyId, generation)) return
      const run = page.runs[0]
      if (run?.served_request_at && stampKey(run.served_request_at) >= stampKey(requestedAt)) {
        stopTracking(strategyId)
        setState(strategyId, { phase: "served", runId: run.id, message: `运行 #${run.id} 已完成` })
        const before = updatedAt(strategyId)
        await (options.refreshServed ? options.refreshServed(strategyId) : refreshList())
        // A newer request started meanwhile (it tracks under a new generation) or the view is gone.
        if (disposed || generations.has(strategyId)) return
        const after = updatedAt(strategyId)
        options.onServed?.(strategyId, run.id, before !== undefined && after !== undefined && before !== after)
        return
      }
    } catch {
      // A transient failure keeps waiting; the give-up deadline still applies.
    }
    if (!isCurrent(strategyId, generation)) return
    if (Date.now() - startedAt >= GIVE_UP_MS) {
      stopTracking(strategyId)
      setState(strategyId, {
        phase: "gave-up",
        message: "5 分钟内未见运行结果：调度进程可能未运行或繁忙，请求仍会保留，稍后刷新查看。",
      })
      return
    }
    schedule(strategyId, generation, requestedAt, startedAt)
  }

  async function requestRun(strategy: Strategy): Promise<void> {
    stopTracking(strategy.id)
    const generation = ++nextGeneration
    generations.set(strategy.id, generation)
    try {
      const requestedAt = await requestStrategyRun(strategy.id)
      if (!isCurrent(strategy.id, generation)) return
      runNow.value[strategy.id] = {
        strategyId: strategy.id,
        requestedAt,
        phase: "waiting",
        runId: null,
        message: "已请求运行，等待调度进程…",
      }
      schedule(strategy.id, generation, requestedAt, Date.now())
    } catch (err) {
      if (!isCurrent(strategy.id, generation)) return
      generations.delete(strategy.id)
      runNow.value[strategy.id] = {
        strategyId: strategy.id,
        requestedAt: "",
        phase: "failed",
        runId: null,
        message: strategyErrorMessage(err, "请求运行失败"),
      }
    }
  }

  /**
   * Follow a run request made elsewhere (the list page in another tab, an earlier visit). `stamp` is
   * that request's `requested_at` when known (the list hands it over in the link): a run that served it
   * before this view loaded still reports done, because serving is judged from the manual runs, not
   * from `run_requested_at` (the API clears that once served). A still-pending `run_requested_at` wins:
   * it is the newest request (each request moves it forward), so a genuine handed-over stamp is never
   * later, and a forged future one cannot hide a real pending request. No-op when already tracked.
   */
  function resumeRun(strategy: Strategy, stamp: string | null = null): void {
    const requestedAt = strategy.run_requested_at ?? stamp
    if (!requestedAt || generations.has(strategy.id) || runNow.value[strategy.id]) return
    const generation = ++nextGeneration
    generations.set(strategy.id, generation)
    runNow.value[strategy.id] = {
      strategyId: strategy.id,
      requestedAt,
      phase: "waiting",
      runId: null,
      message: "已请求运行，等待调度进程…",
    }
    void poll(strategy.id, generation, requestedAt, Date.now())
  }

  function dismissRunNow(strategyId: number): void {
    stopTracking(strategyId)
    const next = { ...runNow.value }
    delete next[strategyId]
    runNow.value = next
  }

  onScopeDispose(() => {
    disposed = true
    for (const id of new Set([...timers.keys(), ...generations.keys()])) stopTracking(id)
  })

  return {
    // Read-only views: state changes only through the actions below.
    strategies: computed(() => strategies.value),
    meta: computed(() => meta.value),
    metaLoading: computed(() => metaLoading.value),
    metaError: computed(() => metaError.value),
    ids,
    loading: computed(() => loading.value),
    error,
    runNow: computed(() => runNow.value),
    load,
    loadMeta,
    loadOne,
    refreshList,
    save,
    toggle,
    remove,
    requestRun,
    resumeRun,
    dismissRunNow,
  }
}
