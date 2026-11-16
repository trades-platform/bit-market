<script setup lang="ts">
import { computed, shallowRef, useTemplateRef, watch } from "vue"
import {
  LineSeries,
  LineStyle,
  createSeriesMarkers,
  type ISeriesApi,
  type AutoscaleInfo,
  type IPriceLine,
  type ISeriesMarkersPluginApi,
  type LineData,
  type MouseEventParams,
  type SeriesMarker,
  type Time,
  type WhitespaceData,
} from "lightweight-charts"
import type { ReplayView, StrategyTrade } from "../../api/strategies"
import { useLightweightChart } from "../../composables/useLightweightChart"
import { type DrawdownStat, isValidNav } from "../../utils/navStats"
import { fmtMoney, fmtNum, fmtShares, fmtWeight } from "../../utils/strategyFormat"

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
  /** For the hover box: the day's holdings and trades. */
  replay: ReplayView
  /** NAV before the first day (1.0 from the start date), else null: the first day has no return. */
  base: number | null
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

/** Per day: the previous valid NAV (or the base) and the running peak (from the base). */
const history = computed(() => {
  const prev: (number | null)[] = []
  const peak: (number | null)[] = []
  let last: number | null = props.base
  let top: number | null = props.base
  props.nav.forEach((value) => {
    prev.push(last)
    if (isValidNav(value)) {
      last = value
      top = top === null ? value : Math.max(top, value)
    }
    peak.push(top)
  })
  return { prev, peak, first: props.base ?? props.nav.find(isValidNav) ?? null }
})

interface HoverInfo {
  date: string
  nav: number
  dayReturn: number | null
  totalReturn: number | null
  drawdown: number | null
  holdings: { code: string; name: string; weight: number | null; shares: number }[]
  cashWeight: number | null
  trades: (StrategyTrade & { pnl: number | null; pnlPct: number | null })[]
  x: number
  y: number
  flip: boolean
}
const hover = shallowRef<HoverInfo | null>(null)
const names = computed(() => new Map(props.replay.members.map((m) => [m.code, m.name])))

/** Business-day times come back from the chart as `{year, month, day}`, not as the string given. */
function dateOf(time: Time | undefined): string | null {
  if (time === undefined) return null
  if (typeof time === "string") return time
  if (typeof time === "number") return new Date(time * 1000).toISOString().slice(0, 10)
  return `${time.year}-${String(time.month).padStart(2, "0")}-${String(time.day).padStart(2, "0")}`
}

function onMove(param: MouseEventParams<Time>): void {
  const date = dateOf(param.time)
  const i = date ? props.dates.indexOf(date) : -1
  const nav = i >= 0 ? props.nav[i] : null
  if (!param.point || !isValidNav(nav)) {
    hover.value = null
    return
  }
  const { prev, peak, first } = history.value
  const { replay } = props
  const holdings = replay.codes
    .filter((code) => replay.series[code]?.held[i])
    .map((code) => ({
      code,
      name: names.value.get(code) ?? "",
      weight: replay.series[code].actual_weight[i],
      shares: replay.series[code].shares[i],
    }))
    .sort((a, b) => (b.weight ?? 0) - (a.weight ?? 0))
  hover.value = {
    date: date!,
    nav,
    dayReturn: prev[i] ? nav / prev[i]! - 1 : null,
    totalReturn: first ? nav / first - 1 : null,
    drawdown: peak[i] ? nav / peak[i]! - 1 : null,
    holdings,
    cashWeight: replay.actual_cash_weight[i] ?? null,
    trades: props.trades.filter((t) => t.date === date).map((t) => ({ ...t, ...sellResult(t, i) })),
    x: param.point.x,
    y: param.point.y,
    flip: param.point.x > (host.value?.clientWidth ?? 0) / 2,
  }
}

/** A sell's realised result against the average cost held before the day (fees on both sides). */
function sellResult(t: StrategyTrade, i: number): { pnl: number | null; pnlPct: number | null } {
  const cost = t.side === "sell" && i > 0 ? props.replay.series[t.code]?.average_cost[i - 1] : null
  if (!cost) return { pnl: null, pnlPct: null }
  const pnl = t.shares * t.fill_price - t.commission - t.shares * cost
  return { pnl, pnlPct: pnl / (t.shares * cost) }
}

function signed(value: number | null): string {
  return value === null ? "—" : `${value > 0 ? "+" : ""}${fmtWeight(value)}`
}

function tone(value: number | null): string {
  return value === null || value === 0 ? "text-gray-700" : value > 0 ? "text-red-600" : "text-green-600"
}

const { chart } = useLightweightChart(host, { rightPriceScale: { visible: true }, timeScale: { borderVisible: false } }, (c) => {
  c.subscribeCrosshairMove(onMove)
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
  <div class="relative">
    <div ref="host" class="h-64 w-full" @mouseleave="hover = null" />
    <div
      v-if="hover"
      class="pointer-events-none absolute z-10 min-w-48 rounded border border-gray-200 bg-white/95 px-2 py-1.5 text-xs shadow-md"
      :style="{
        top: `${Math.max(hover.y - 20, 0)}px`,
        ...(hover.flip ? { right: `calc(100% - ${hover.x - 16}px)` } : { left: `${hover.x + 16}px` }),
      }"
    >
      <p class="mb-1 font-medium text-gray-700">{{ hover.date }}</p>
      <dl class="grid grid-cols-[auto_auto] gap-x-3 tabular-nums">
        <dt class="text-gray-400">净值</dt><dd class="text-right text-gray-800">{{ fmtNum(hover.nav) }}</dd>
        <dt class="text-gray-400">当日</dt><dd class="text-right" :class="tone(hover.dayReturn)">{{ signed(hover.dayReturn) }}</dd>
        <dt class="text-gray-400">累计</dt><dd class="text-right" :class="tone(hover.totalReturn)">{{ signed(hover.totalReturn) }}</dd>
        <dt class="text-gray-400">回撤</dt><dd class="text-right" :class="hover.drawdown ? 'text-green-600' : 'text-gray-700'">{{ signed(hover.drawdown) }}</dd>
      </dl>
      <p class="mt-1.5 text-gray-400">持仓</p>
      <ul>
        <li v-for="h in hover.holdings" :key="h.code" class="flex justify-between gap-3 whitespace-nowrap">
          <span><span class="font-mono">{{ h.code }}</span> {{ h.name }}</span>
          <span class="tabular-nums text-gray-600">{{ fmtWeight(h.weight) }}</span>
        </li>
        <li v-if="hover.cashWeight" class="flex justify-between gap-3 text-gray-500">
          <span>现金</span><span class="tabular-nums">{{ fmtWeight(hover.cashWeight) }}</span>
        </li>
      </ul>
      <template v-if="hover.trades.length">
        <p class="mt-1.5 text-gray-400">成交</p>
        <ul>
          <li v-for="t in hover.trades" :key="t.trade_id" class="whitespace-nowrap">
            <span :class="t.side === 'sell' ? 'text-green-600' : 'text-red-600'">{{ t.side === "sell" ? "卖" : "买" }}</span>
            <span class="ml-1 font-mono">{{ t.code }}</span> {{ names.get(t.code) ?? "" }}
            <span class="text-gray-500">{{ fmtShares(t.shares) }} 股 @ {{ fmtNum(t.fill_price, 3) }}</span>
            <span v-if="t.pnl !== null" class="ml-1 font-medium" :class="tone(t.pnl)">
              {{ t.pnl > 0 ? "+" : "" }}{{ fmtMoney(t.pnl) }}（{{ signed(t.pnlPct) }}）
            </span>
          </li>
        </ul>
      </template>
    </div>
  </div>
</template>
