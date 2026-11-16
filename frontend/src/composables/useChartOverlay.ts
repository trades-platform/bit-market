import { shallowRef } from "vue"

export interface ChartTarget {
  code: string
  name?: string
  type?: string
  market?: string | null
}

/** The instrument whose K-line chart is shown over the page (one at a time, app-wide). */
const target = shallowRef<ChartTarget | null>(null)

export function useChartOverlay() {
  return {
    target,
    openChart: (t: ChartTarget) => (target.value = t),
    closeChart: () => (target.value = null),
  }
}
