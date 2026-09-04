import { reactive, ref, watch, type Ref } from "vue"
import {
  getKlineIndicators,
  getKlinePayload,
} from "../api/kline"
import {
  defaultIndicatorConfig,
  type ChartPayload,
  type IndicatorConfig,
} from "../components/chart/types"

function debounce<A extends unknown[]>(fn: (...args: A) => void, delay: number) {
  let timer: ReturnType<typeof setTimeout> | undefined
  return (...args: A) => {
    if (timer) clearTimeout(timer)
    timer = setTimeout(() => fn(...args), delay)
  }
}

/**
 * Orchestrates K-line data for a single symbol: full payload loading, debounced
 * indicator updates, and range analysis. Presentational components stay thin.
 */
export function useKline(
  symbol: string,
  interval = "1d",
  start = "-1y",
  // View-scoped RS benchmark override (temporary switch from the pane
  // picker): merged into the request as an explicit benchmark list. Lives in
  // the view, never in the (global, persisted) chart preferences.
  rsOverride?: Ref<string | null>,
) {
  const config = reactive<IndicatorConfig>(defaultIndicatorConfig())
  const payload = ref<ChartPayload | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  function requestConfig(): IndicatorConfig {
    return rsOverride?.value
      ? { ...config, rs: { ...config.rs, benchmarks: [rsOverride.value] } }
      : config
  }

  // Request epoch: rapid benchmark switches fire overlapping loads; only the
  // newest may write (a slow earlier response would show a stale benchmark).
  let loadEpoch = 0

  async function load(): Promise<void> {
    const seq = ++loadEpoch
    loading.value = true
    error.value = null
    try {
      const result = await getKlinePayload(symbol, requestConfig(), interval, start)
      if (seq !== loadEpoch) return
      payload.value = result
    } catch {
      error.value = "加载 K 线数据失败"
    } finally {
      loading.value = false
    }
  }

  const refreshIndicators = debounce(async () => {
    if (!payload.value) return
    try {
      const res = await getKlineIndicators(symbol, requestConfig(), interval, start)
      payload.value = {
        ...payload.value,
        indicators: res.indicators,
        indicator_map: res.indicator_map,
        indicator_styles: res.indicator_styles,
        sub_panels: res.sub_panels,
      }
    } catch {
      error.value = "更新指标失败"
    }
  }, 300)

  watch(config, () => refreshIndicators(), { deep: true })

  return { config, payload, loading, error, load }
}
