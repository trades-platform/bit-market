import { reactive, ref, watch } from "vue"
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
export function useKline(symbol: string, interval = "1d", start = "-1y") {
  const config = reactive<IndicatorConfig>(defaultIndicatorConfig())
  const payload = ref<ChartPayload | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function load(): Promise<void> {
    loading.value = true
    error.value = null
    try {
      payload.value = await getKlinePayload(symbol, config, interval, start)
    } catch {
      error.value = "加载 K 线数据失败"
    } finally {
      loading.value = false
    }
  }

  const refreshIndicators = debounce(async () => {
    if (!payload.value) return
    try {
      const res = await getKlineIndicators(symbol, config, interval, start)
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
