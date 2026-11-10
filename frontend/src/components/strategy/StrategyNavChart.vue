<script setup lang="ts">
import { useTemplateRef, watch } from "vue"
import {
  LineSeries,
  createSeriesMarkers,
  type ISeriesApi,
  type ISeriesMarkersPluginApi,
  type SeriesMarker,
  type Time,
} from "lightweight-charts"
import type { StrategyTrade } from "../../api/strategies"
import { useLightweightChart } from "../../composables/useLightweightChart"
import type { DrawdownStat } from "../../utils/navStats"

// NAV line from the start date, with a marker on each trade day (buys below, sells above). Trade
// markers carry no text: with daily rotation, per-trade labels overlap into noise; the day table and
// run history name the codes. The window's maximum drawdown is drawn over its falling leg (peak →
// trough) in amber, with 峰值 / 谷底 / 恢复 markers.
const props = defineProps<{ dates: string[]; nav: number[]; trades: StrategyTrade[]; drawdown: DrawdownStat | null }>()

const DRAWDOWN_COLOR = "#d97706"

const host = useTemplateRef<HTMLDivElement>("host")
let series: ISeriesApi<"Line"> | null = null
let drawdownLine: ISeriesApi<"Line"> | null = null
let markers: ISeriesMarkersPluginApi<Time> | null = null

const { chart } = useLightweightChart(host, { rightPriceScale: { visible: true }, timeScale: { borderVisible: false } }, (c) => {
  const priceFormat = { type: "price", precision: 4, minMove: 0.0001 } as const
  series = c.addSeries(LineSeries, { color: "#2563eb", lineWidth: 2, priceFormat })
  drawdownLine = c.addSeries(LineSeries, {
    color: DRAWDOWN_COLOR,
    lineWidth: 3,
    priceFormat,
    lastValueVisible: false,
    priceLineVisible: false,
    crosshairMarkerVisible: false,
  })
  markers = createSeriesMarkers(series, [])
})

function render(): void {
  if (!series || !markers || !drawdownLine) return
  series.setData(props.dates.map((d, i) => ({ time: d as Time, value: props.nav[i] })))
  const dd = props.drawdown && props.drawdown.depth > 0 ? props.drawdown : null
  const peakAt = dd ? props.dates.indexOf(dd.peak.date) : -1
  const troughAt = dd ? props.dates.indexOf(dd.trough.date) : -1
  drawdownLine.setData(
    peakAt >= 0 && troughAt >= peakAt
      ? props.dates.slice(peakAt, troughAt + 1).map((d, k) => ({ time: d as Time, value: props.nav[peakAt + k] }))
      : [],
  )
  const byDay = new Map<string, { buy: boolean; sell: boolean }>()
  for (const t of props.trades) {
    const entry = byDay.get(t.date) ?? { buy: false, sell: false }
    entry[t.side === "sell" ? "sell" : "buy"] = true
    byDay.set(t.date, entry)
  }
  const list: SeriesMarker<Time>[] = []
  for (const day of [...byDay.keys()].sort()) {
    const entry = byDay.get(day)!
    if (entry.sell)
      list.push({ time: day as Time, position: "aboveBar", shape: "arrowDown", color: "#16a34a", size: 0.5 })
    if (entry.buy)
      list.push({ time: day as Time, position: "belowBar", shape: "arrowUp", color: "#dc2626", size: 0.5 })
  }
  if (dd) {
    list.push({ time: dd.peak.date as Time, position: "aboveBar", shape: "circle", color: DRAWDOWN_COLOR, size: 0.8, text: "峰值" })
    list.push({ time: dd.trough.date as Time, position: "belowBar", shape: "circle", color: DRAWDOWN_COLOR, size: 0.8, text: "谷底" })
    if (dd.recovery)
      list.push({ time: dd.recovery.date as Time, position: "aboveBar", shape: "circle", color: DRAWDOWN_COLOR, size: 0.8, text: "恢复" })
  }
  // Markers must be in time order.
  list.sort((a, b) => (String(a.time) < String(b.time) ? -1 : String(a.time) > String(b.time) ? 1 : 0))
  markers.setMarkers(list)
  chart.value?.timeScale().fitContent()
}

watch([chart, () => props.dates, () => props.nav, () => props.trades, () => props.drawdown], render)
</script>

<template>
  <div ref="host" class="h-64 w-full" />
</template>
