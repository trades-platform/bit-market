<script setup lang="ts">
import { ref, watch, onMounted, onBeforeUnmount, nextTick } from "vue"
import {
  createChart,
  CandlestickSeries,
  HistogramSeries,
  LineSeries,
  LineStyle,
  type IChartApi,
  type LineWidth,
  type Time,
} from "lightweight-charts"
import type { ChartPayload } from "./types"

// One cell of the client-rendered image wall. It reports when it scrolls into
// view (IntersectionObserver) so the parent can coalesce visible cells into
// batched payload requests, then draws the returned payload locally with
// lightweight-charts. Rendering on the client removes the server-side
// matplotlib bottleneck; the chart here is purely presentational (no crosshair,
// scroll or scale) so a wall of them reads like static thumbnails.
const props = defineProps<{
  code: string
  name: string
  payload?: ChartPayload
  failed?: boolean
  version: number
}>()

const emit = defineEmits<{ visible: [code: string]; open: [] }>()

const UP_COLOR = "#ef5350"
const DOWN_COLOR = "#26a69a"

const root = ref<HTMLElement | null>(null)
const chartEl = ref<HTMLElement | null>(null)
const visible = ref(false)
let observer: IntersectionObserver | null = null
let resizeObserver: ResizeObserver | null = null
let chart: IChartApi | null = null

/** Parse a payload date string into a lightweight-charts `Time`. Date-only stays
 *  a business-day string; intraday becomes a UTC unix timestamp. */
function toTime(d: string): Time {
  const [datePart, timePart] = d.split(/[ T]/)
  if (!timePart) return datePart as Time
  const [y, mo, da] = datePart.split("-").map(Number)
  const [h, mi, s] = timePart.split(":").map(Number)
  return (Date.UTC(y, mo - 1, da, h, mi, s || 0) / 1000) as Time
}

function ensureChart(): IChartApi | null {
  if (chart || !chartEl.value) return chart
  chart = createChart(chartEl.value, {
    width: chartEl.value.clientWidth || 300,
    height: chartEl.value.clientHeight || 200,
    layout: { attributionLogo: false },
    leftPriceScale: { visible: false },
    rightPriceScale: { visible: false },
    timeScale: { visible: false, borderVisible: false },
    handleScroll: false,
    handleScale: false,
    crosshair: {
      vertLine: { visible: false, labelVisible: false },
      horzLine: { visible: false, labelVisible: false },
    },
    grid: {
      vertLines: { visible: false },
      horzLines: { color: "#f4f4f4" },
    },
  })
  return chart
}

function renderPayload(payload: ChartPayload): void {
  const c = ensureChart()
  if (!c) return
  // No `clear all` API: remove every series before rebuilding.
  for (const s of c.panes().flatMap((p) => p.getSeries())) c.removeSeries(s)

  const times: Time[] = payload.dates.map((d) => toTime(d))
  const isIntraday = payload.dates.some((d) => d.includes(" ") || d.includes("T"))
  c.applyOptions({ timeScale: { timeVisible: isIntraday, secondsVisible: false } })

  const candles = c.addSeries(CandlestickSeries, {
    upColor: UP_COLOR,
    downColor: DOWN_COLOR,
    borderUpColor: UP_COLOR,
    borderDownColor: DOWN_COLOR,
    wickUpColor: UP_COLOR,
    wickDownColor: DOWN_COLOR,
    priceLineVisible: false,
    lastValueVisible: false,
  })
  candles.setData(
    payload.dates.map((_, i) => ({
      time: times[i],
      open: payload.open[i],
      high: payload.high[i],
      low: payload.low[i],
      close: payload.close[i],
    })),
  )

  const lineData = (col: string) =>
    (payload.indicators[col] ?? []).map((v, i) =>
      v == null ? { time: times[i] } : { time: times[i], value: v },
    )

  // Moving averages on the price pane.
  for (const [key, cols] of Object.entries(payload.indicator_map)) {
    if (!key.startsWith("ma_")) continue
    const style = payload.indicator_styles?.[key]
    const series = c.addSeries(LineSeries, {
      lineWidth: (style?.width ?? 1) as LineWidth,
      color: style?.color,
      priceLineVisible: false,
      lastValueVisible: false,
    })
    series.setData(lineData(cols[0]))
  }

  // Bollinger Bands on the price pane (dashed via the payload's style
  // contract — no renderer-side constant).
  if (payload.indicator_map.boll) {
    const bollStyle = payload.indicator_styles?.boll
    for (const col of payload.indicator_map.boll) {
      const series = c.addSeries(LineSeries, {
        lineWidth: (bollStyle?.width ?? 1) as LineWidth,
        color: bollStyle?.color ?? "#FB8C00",
        lineStyle: bollStyle?.lineStyle === "dashed" ? LineStyle.Dashed : LineStyle.Solid,
        priceLineVisible: false,
        lastValueVisible: false,
      })
      series.setData(lineData(col))
    }
  }

  // Automatic trendline: red for rising support, green for falling
  // resistance (the payload style carries it); a break shows solely as
  // the series stopping at its break bar. Mirrors lightweightRenderer so
  // the wall reads exactly like the single-symbol modal. The cell's
  // series share the default price scale (no priceScaleId overrides
  // here, unlike the modal's left-scale layout).
  if (payload.indicator_map.trend_1) {
    const meta = payload.trend_meta?.trend_1
    const style = payload.indicator_styles?.trend_1
    const series = c.addSeries(LineSeries, {
      lineWidth: (style?.width ?? 2) as LineWidth,
      color: style?.color ?? (meta?.dir === "down" ? DOWN_COLOR : UP_COLOR),
      lineStyle: style?.lineStyle === "dashed" ? LineStyle.Dashed : LineStyle.Solid,
      priceLineVisible: false,
      lastValueVisible: false,
    })
    series.setData(lineData(payload.indicator_map.trend_1[0]))
  }

  // Sub-panels (volume / macd), each in its own pane below the price pane.
  payload.sub_panels.forEach((panel, idx) => {
    const paneIndex = idx + 1
    if (panel === "volume") {
      const vol = c.addSeries(
        HistogramSeries,
        { priceFormat: { type: "volume" }, priceLineVisible: false, lastValueVisible: false },
        paneIndex,
      )
      vol.setData(
        payload.volume.map((v, i) => ({
          time: times[i],
          value: v,
          color: payload.close[i] >= payload.open[i] ? UP_COLOR : DOWN_COLOR,
        })),
      )
    } else if (panel === "macd" && payload.indicator_map.macd) {
      const [line, signal, hist] = payload.indicator_map.macd
      const fastColor = payload.indicator_styles?.ma_20?.color ?? "#FF1493"
      const slowColor = payload.indicator_styles?.ma_60?.color ?? "#228B22"
      const histSeries = c.addSeries(
        HistogramSeries,
        { priceLineVisible: false, lastValueVisible: false },
        paneIndex,
      )
      histSeries.setData(
        (payload.indicators[hist] ?? []).map((v, i) => ({
          time: times[i],
          value: v ?? 0,
          color: (v ?? 0) >= 0 ? UP_COLOR : DOWN_COLOR,
        })),
      )
      const lineSeries = c.addSeries(
        LineSeries,
        { lineWidth: 1, color: fastColor, priceLineVisible: false, lastValueVisible: false },
        paneIndex,
      )
      lineSeries.setData(lineData(line))
      const signalSeries = c.addSeries(
        LineSeries,
        { lineWidth: 1, color: slowColor, priceLineVisible: false, lastValueVisible: false },
        paneIndex,
      )
      signalSeries.setData(lineData(signal))
    }
  })

  c.timeScale().fitContent()

  // Give the price pane the bulk of the height, sub-panels a sliver.
  const panes = c.panes()
  if (panes.length > 1) {
    panes[0].setStretchFactor(4)
    for (let i = 1; i < panes.length; i++) panes[i].setStretchFactor(1)
  }
}

function disposeChart(): void {
  if (chart) {
    chart.remove()
    chart = null
  }
}

onMounted(() => {
  observer = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting && !visible.value) {
          visible.value = true
          emit("visible", props.code)
        }
      }
    },
    { rootMargin: "200px" },
  )
  if (root.value) observer.observe(root.value)

  resizeObserver = new ResizeObserver(() => {
    if (chart && chartEl.value) {
      chart.resize(chartEl.value.clientWidth, chartEl.value.clientHeight)
    }
  })
  if (chartEl.value) resizeObserver.observe(chartEl.value)
})

onBeforeUnmount(() => {
  observer?.disconnect()
  resizeObserver?.disconnect()
  disposeChart()
})

// Draw whenever a (new) payload arrives.
watch(
  () => props.payload,
  async (payload) => {
    if (!payload) return
    await nextTick()
    renderPayload(payload)
  },
  { immediate: true },
)

// Re-request once visible when the shared config / interval changes.
watch(
  () => props.version,
  () => {
    if (visible.value) emit("visible", props.code)
  },
)
</script>

<template>
  <button
    ref="root"
    type="button"
    class="group flex flex-col overflow-hidden rounded-lg border border-gray-200 bg-white text-left transition hover:border-blue-400 hover:shadow"
    @click="emit('open')"
  >
    <div class="flex items-baseline gap-1.5 border-b border-gray-100 px-2 py-0.5 sm:px-3 sm:py-1.5">
      <span class="min-w-0 truncate text-xs font-medium text-gray-800 group-hover:text-blue-600 sm:text-sm">{{ name }}</span>
      <span class="font-mono text-[10px] text-gray-400 sm:text-xs">{{ code }}</span>
    </div>
    <!-- Phones keep one full-width column (best horizontal candle resolution)
         but use a flatter card so ~2.5-3 charts fit per screen; candle clarity
         depends on width, not height, so the shorter card costs nothing. -->
    <div class="relative aspect-[5/2] w-full bg-white sm:aspect-[3/2]">
      <!-- The chart is purely visual; clicks pass through to the cell button. -->
      <div ref="chartEl" class="absolute inset-0 h-full w-full" style="pointer-events: none" />
      <span
        v-if="failed"
        class="absolute inset-0 flex items-center justify-center bg-white text-xs text-red-500"
      >加载失败</span>
      <span
        v-else-if="!payload && visible"
        class="absolute inset-0 flex items-center justify-center bg-white text-xs text-gray-400"
      >加载中…</span>
      <span
        v-else-if="!payload"
        class="absolute inset-0 flex items-center justify-center bg-white text-xs text-gray-300"
      >滚动加载…</span>
    </div>
  </button>
</template>
