import { onBeforeUnmount, onMounted, shallowRef, type Ref } from "vue"
import { createChart, type ChartOptions, type DeepPartial, type IChartApi } from "lightweight-charts"

/**
 * Create a lightweight-charts chart on an element when it mounts, keep it sized to the element,
 * and dispose of it on unmount. `setup` runs once the chart exists (add series there).
 */
export function useLightweightChart(
  el: Readonly<Ref<HTMLElement | null>>,
  options: DeepPartial<ChartOptions> = {},
  setup?: (chart: IChartApi) => void,
) {
  // An external library object: kept out of Vue's deep proxying.
  const chart = shallowRef<IChartApi | null>(null)
  let observer: ResizeObserver | null = null

  onMounted(() => {
    const host = el.value
    if (!host) return
    const instance = createChart(host, {
      width: host.clientWidth || 600,
      height: host.clientHeight || 300,
      layout: { attributionLogo: false, fontSize: 11 },
      ...options,
    })
    chart.value = instance
    setup?.(instance)
    observer = new ResizeObserver(() => {
      instance.resize(host.clientWidth, host.clientHeight)
    })
    observer.observe(host)
  })

  onBeforeUnmount(() => {
    observer?.disconnect()
    observer = null
    chart.value?.remove()
    chart.value = null
  })

  return { chart }
}
