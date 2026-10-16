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

// NAV line from the start date, with a marker on each trade day (buys below, sells above). Markers
// carry no text: with daily rotation, per-trade labels overlap into noise; the day table and run
// history name the codes.
const props = defineProps<{ dates: string[]; nav: number[]; trades: StrategyTrade[] }>()

const host = useTemplateRef<HTMLDivElement>("host")
let series: ISeriesApi<"Line"> | null = null
let markers: ISeriesMarkersPluginApi<Time> | null = null

const { chart } = useLightweightChart(host, { rightPriceScale: { visible: true }, timeScale: { borderVisible: false } }, (c) => {
  series = c.addSeries(LineSeries, { color: "#2563eb", lineWidth: 2, priceFormat: { type: "price", precision: 4, minMove: 0.0001 } })
  markers = createSeriesMarkers(series, [])
})

function render(): void {
  if (!series || !markers) return
  series.setData(props.dates.map((d, i) => ({ time: d as Time, value: props.nav[i] })))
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
  markers.setMarkers(list)
  chart.value?.timeScale().fitContent()
}

watch([chart, () => props.dates, () => props.nav, () => props.trades], render)
</script>

<template>
  <div ref="host" class="h-64 w-full" />
</template>
