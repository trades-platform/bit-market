<script setup lang="ts">
import { useTemplateRef, watch } from "vue"
import {
  LineSeries,
  LineStyle,
  createSeriesMarkers,
  type ISeriesApi,
  type AutoscaleInfo,
  type IPriceLine,
  type ISeriesMarkersPluginApi,
  type LineData,
  type SeriesMarker,
  type Time,
  type WhitespaceData,
} from "lightweight-charts"
import type { StrategyTrade } from "../../api/strategies"
import { useLightweightChart } from "../../composables/useLightweightChart"
import { type DrawdownStat, isValidNav } from "../../utils/navStats"

// NAV line from the start date, with a marker on each trade day (buys below, sells above). Trade
// markers carry no text: with daily rotation, per-trade labels overlap into noise; the day table and
// run history name the codes. The window's maximum drawdown is drawn over its falling leg (peak →
// trough) in amber, with 峰值 / 谷底 / 恢复 markers; a peak at the initial capital (before the first
// day, so dateless) is a 初始资金 price line instead. A missing or invalid NAV (the statistics skip it
// too) is a gap: a whitespace point keeps its date on the axis, and a trade marker there is dropped,
// as it has no value to sit on.
const props = defineProps<{
  dates: string[]
  nav: (number | null)[]
  trades: StrategyTrade[]
  drawdown: DrawdownStat | null
}>()

const DRAWDOWN_COLOR = "#d97706"

const host = useTemplateRef<HTMLDivElement>("host")
let series: ISeriesApi<"Line"> | null = null
let drawdownLine: ISeriesApi<"Line"> | null = null
let markers: ISeriesMarkersPluginApi<Time> | null = null
let basePeakLine: IPriceLine | null = null
/**
 * The initial capital while it is the drawdown peak, else null. Price lines take no part in
 * autoscaling, so the NAV series widens its range to it: after a first-day loss the line would
 * otherwise sit outside the chart. Null leaves the library's own range untouched.
 */
let autoscaleBase: number | null = null

const { chart } = useLightweightChart(host, { rightPriceScale: { visible: true }, timeScale: { borderVisible: false } }, (c) => {
  const priceFormat = { type: "price", precision: 4, minMove: 0.0001 } as const
  series = c.addSeries(LineSeries, {
    color: "#2563eb",
    lineWidth: 2,
    priceFormat,
    autoscaleInfoProvider: (original: () => AutoscaleInfo | null) => {
      const info = original()
      if (autoscaleBase === null || !info?.priceRange) return info
      const { minValue, maxValue } = info.priceRange
      return { ...info, priceRange: { minValue: Math.min(minValue, autoscaleBase), maxValue: Math.max(maxValue, autoscaleBase) } }
    },
  })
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
  const dd = props.drawdown && props.drawdown.depth > 0 ? props.drawdown : null
  autoscaleBase = dd && dd.peak.date === null ? dd.peak.nav : null
  const points = props.dates.map((d, i): LineData<Time> | WhitespaceData<Time> => {
    const value = props.nav[i]
    return isValidNav(value) ? { time: d as Time, value } : { time: d as Time }
  })
  series.setData(points)
  const valid = new Set(props.dates.filter((_, i) => isValidNav(props.nav[i])))

  // An initial-capital peak starts the leg at the first day.
  const peakAt = dd ? (dd.peak.date === null ? 0 : props.dates.indexOf(dd.peak.date)) : -1
  const troughAt = dd ? props.dates.indexOf(dd.trough.date) : -1
  drawdownLine.setData(
    peakAt >= 0 && troughAt >= peakAt ? points.slice(peakAt, troughAt + 1).filter((p): p is LineData<Time> => "value" in p) : [],
  )
  if (basePeakLine) series.removePriceLine(basePeakLine)
  basePeakLine =
    dd && dd.peak.date === null
      ? series.createPriceLine({ price: dd.peak.nav, color: DRAWDOWN_COLOR, lineStyle: LineStyle.Dashed, lineWidth: 1, axisLabelVisible: true, title: "初始资金" })
      : null

  const byDay = new Map<string, { buy: boolean; sell: boolean }>()
  for (const t of props.trades) {
    if (!valid.has(t.date)) continue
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
    if (dd.peak.date !== null)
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
