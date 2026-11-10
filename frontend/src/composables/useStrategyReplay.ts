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

const RUN_PAGE = 20

/**
 * The stored daily history and the run history of one strategy.
 *
 * Switching strategies quickly must never show the previous strategy's data, so every response is
 * checked against a generation counter taken when its request started (stale-response guard). A
 * failed replay clears the chart data instead of leaving the last one up. Run details are fetched
 * once per run and cached for the strategy's lifetime: a stored run never changes, so refreshing
 * the history keeps them (only failed fetches are forgotten, to be retried).
 *
 * A window fetches one day more than it shows, to learn whether earlier history exists
 * (`replayComplete`): see `windowReplay`.
 */
export function useStrategyReplay(strategyId: Ref<number | null>, days: Ref<number | null>) {
  const replay = shallowRef<ReplayView | null>(null)
  const replayLoading = shallowRef(false)
  const replayError = shallowRef("")
  /** The strategy has no stored days yet (never run since creation or the last reset). */
  const replayEmpty = shallowRef(false)
  /** The loaded view holds the whole stored history, which starts at the strategy's first day. */
  const replayComplete = shallowRef(false)
  const runs = ref<StrategyRun[]>([])
  const nextBefore = shallowRef<number | null>(null)
  const runsLoading = shallowRef(false)
  const runsError = shallowRef("")
  const details = ref<Record<number, StrategyRunDetail>>({})
  const detailErrors = ref<Record<number, string>>({})
  const pendingDetails = new Set<number>()
  let replayGeneration = 0
  let runsGeneration = 0
  // Bumped only when the strategy changes: details belong to one strategy.
  let detailGeneration = 0

  async function loadReplay(): Promise<void> {
    const id = strategyId.value
    const generation = ++replayGeneration
    replay.value = null
    replayError.value = ""
    replayEmpty.value = false
    replayComplete.value = false
    if (id === null) return
    replayLoading.value = true
    try {
      const limit = days.value
      const view = await getStrategyHistory(id, limit === null ? undefined : limit + 1)
      if (generation === replayGeneration) {
        const windowed = view === null ? null : windowReplay(view, limit)
        replay.value = windowed?.view ?? null
        replayComplete.value = windowed?.complete ?? false
        replayEmpty.value = view === null
      }
    } catch (err) {
      if (generation === replayGeneration) replayError.value = strategyErrorMessage(err, "加载每日状态失败")
    } finally {
      if (generation === replayGeneration) replayLoading.value = false
    }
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
    runsLoading.value = true
    try {
      const page = await listStrategyRuns(id, { limit: RUN_PAGE, before: more ? nextBefore.value : null })
      if (generation !== runsGeneration || id !== strategyId.value) return
      runs.value = more ? [...runs.value, ...page.runs] : page.runs
      nextBefore.value = page.next_before
    } catch (err) {
      if (generation === runsGeneration) runsError.value = strategyErrorMessage(err, "加载运行记录失败")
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

  async function refresh(): Promise<void> {
    await Promise.all([loadReplay(), loadRuns()])
  }

  watch(
    strategyId,
    () => {
      detailGeneration++
      details.value = {}
      pendingDetails.clear()
      void refresh()
    },
    { immediate: true },
  )
  watch(days, () => void loadReplay())

  return {
    replay: computed(() => replay.value),
    replayLoading: computed(() => replayLoading.value),
    replayError: computed(() => replayError.value),
    replayEmpty: computed(() => replayEmpty.value),
    replayComplete: computed(() => replayComplete.value),
    runs: computed(() => runs.value),
    hasMoreRuns: computed(() => nextBefore.value !== null),
    runsLoading: computed(() => runsLoading.value),
    runsError: computed(() => runsError.value),
    details: computed(() => details.value),
    detailErrors: computed(() => detailErrors.value),
    refresh,
    loadReplay,
    loadMoreRuns: () => loadRuns(true),
    loadDetail,
  }
}
