<script setup lang="ts">
import { computed, shallowRef, useTemplateRef, watch } from "vue"
import {
  LineSeries,
  LineStyle,
  createSeriesMarkers,
  type IChartApi,
  type ISeriesApi,
  type ISeriesMarkersPluginApi,
  type LineData,
  type MouseEventParams,
  type SeriesMarker,
  type Time,
  type WhitespaceData,
} from "lightweight-charts"
import type { ReplayView, StrategyPreset } from "../../api/strategies"
import { useLightweightChart } from "../../composables/useLightweightChart"
import { codeColors, fmtNum } from "../../utils/strategyFormat"

// Raw (pre-gate) primary and secondary scores per code in two panes, with the gate thresholds,
// faded gated-out points, target-day (●) and held-day (■) markers; clicking selects a day.
const props = defineProps<{ replay: ReplayView; preset: StrategyPreset | null; selectedDate: string | null }>()
const emit = defineEmits<{ "select-date": [date: string] }>()
/** Codes hidden from the legend; a model so the page can keep it while the chart is unmounted. */
const hidden = defineModel<Set<string>>("hidden", { default: () => new Set() })

const host = useTemplateRef<HTMLDivElement>("host")

interface CodeSeries {
  lines: ISeriesApi<"Line">[]
  markers: ISeriesMarkersPluginApi<Time> | null
}
let perCode = new Map<string, CodeSeries>()
let helpers: ISeriesApi<"Line">[] = []
/** Beyond this many days, a code's ●/■ marks only the day it becomes target/held. */
const SPARSE_MARKERS_AFTER = 300
/** Each code's full marker list, restored when the code is shown again. */
const markerCache = new Map<string, SeriesMarker<Time>[]>()

const sparseMarkers = computed(() => props.replay.dates.length > SPARSE_MARKERS_AFTER)
const names = computed(() => new Map(props.replay.members.map((m) => [m.code, m.name])))
const colors = computed(() => codeColors(props.replay.codes))
const legend = computed(() =>
  props.replay.codes.map((code) => ({ code, name: names.value.get(code) ?? "", color: colors.value.get(code)! })),
)
const roleLabels = computed(() =>
  props.replay.roles.map((r) => props.preset?.roles.find((p) => p.name === r)?.label ?? r),
)
/** Where pane `i` sits: 上/下 for the two-role presets (as before), 上/中/下 for three, else numbered. */
function paneName(i: number): string {
  const n = roleLabels.value.length
  if (n <= 3) return (n === 3 ? ["上", "中", "下"] : ["上", "下"])[i]
  return `第${i + 1}栏`
}

function fade(hex: string): string {
  const n = parseInt(hex.slice(1), 16)
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},0.25)`
}

/** Business-day times come back from the chart as `{year, month, day}`, not as the string given. */
function dateOf(time: Time | undefined): string | null {
  if (time === undefined) return null
  if (typeof time === "string") return time
  if (typeof time === "number") return new Date(time * 1000).toISOString().slice(0, 10)
  return `${time.year}-${String(time.month).padStart(2, "0")}-${String(time.day).padStart(2, "0")}`
}

function onClick(param: MouseEventParams<Time>): void {
  const date = dateOf(param.time)
  if (date) emit("select-date", date)
}

interface HoverRow {
  code: string
  name: string
  color: string
  raw: (number | null)[]
  passed: boolean[]
  target: boolean
  held: boolean
}
/** The hovered day's visible codes (highest first-role score first) and where to draw the box. */
const hover = shallowRef<{ date: string; rows: HoverRow[]; x: number; y: number; flip: boolean } | null>(null)

function onMove(param: MouseEventParams<Time>): void {
  const date = dateOf(param.time)
  const i = date ? props.replay.dates.indexOf(date) : -1
  if (!param.point || i < 0) {
    hover.value = null
    return
  }
  const { replay } = props
  const rows = replay.codes
    .filter((code) => !hidden.value.has(code))
    .map((code) => {
      const s = replay.series[code]
      return {
        code,
        name: names.value.get(code) ?? "",
        color: colors.value.get(code)!,
        raw: replay.roles.map((r) => (s[`${r}_raw`][i] as number | null) ?? null),
        passed: replay.roles.map((r) => s[`${r}_gate`][i] === "pass"),
        target: !!s.target[i],
        held: !!s.held[i],
      }
    })
    .sort((a, b) => (b.raw[0] ?? -Infinity) - (a.raw[0] ?? -Infinity))
  const width = host.value?.clientWidth ?? 0
  hover.value = { date: date!, rows, x: param.point.x, y: param.point.y, flip: param.point.x > width / 2 }
}

const { chart } = useLightweightChart(
  host,
  { rightPriceScale: { visible: true }, timeScale: { borderVisible: false }, crosshair: { mode: 0 } },
  (c) => {
    c.subscribeClick(onClick)
    c.subscribeCrosshairMove(onMove)
  },
)

function clear(c: IChartApi): void {
  for (const s of perCode.values()) {
    s.markers?.detach()
    for (const line of s.lines) c.removeSeries(line)
  }
  for (const h of helpers) c.removeSeries(h)
  perCode = new Map()
  helpers = []
  markerCache.clear()
}

function render(): void {
  const c = chart.value
  if (!c) return
  clear(c)
  const { replay } = props
  const times = replay.dates.map((d) => d as Time)
  replay.roles.forEach((role, pane) => {
    // Gate thresholds drawn as price lines on an invisible helper series spanning every day,
    // so they stay visible (and in the autoscale) whichever codes are hidden.
    const spec = props.preset?.roles.find((r) => r.name === role)
    // A blend component may have no bounds at all (efficiency): draw only the bounds it has.
    const bounds = spec
      ? [
          ...(spec.minimum !== null ? [{ price: spec.minimum, title: "下限" }] : []),
          ...(spec.maximum ? [{ price: spec.maximum, title: "上限" }] : []),
        ]
      : []
    const gates = bounds.map((b) => b.price)
    if (gates.length) {
      // Price lines are not part of autoscaling, so the helper reports every gate bound as its range:
      // the upper gate stays on screen with low scores, and with every code hidden.
      // A single bound would give a zero-height range when every code is hidden: pad it a little.
      const pad = gates.length > 1 ? 0 : Math.max(Math.abs(gates[0]) * 0.5, 0.01)
      const low = Math.min(...gates) - pad
      const high = Math.max(...gates) + pad
      const helper = c.addSeries(
        LineSeries,
        {
          lineVisible: false,
          lastValueVisible: false,
          priceLineVisible: false,
          crosshairMarkerVisible: false,
          autoscaleInfoProvider: () => ({ priceRange: { minValue: low, maxValue: high } }),
        },
        pane,
      )
      helper.setData(times.map((time) => ({ time, value: gates[0] })))
      bounds.forEach(({ price, title }) =>
        helper.createPriceLine({
          price,
          color: "#9ca3af",
          lineStyle: LineStyle.Dashed,
          lineWidth: 1,
          axisLabelVisible: true,
          title,
        }),
      )
      helpers.push(helper)
    }
  })

  replay.codes.forEach((code) => {
    const color = colors.value.get(code)!
    const series = replay.series[code]
    const lines = replay.roles.map((role, pane) => {
      const raw = series[`${role}_raw`] as (number | null)[]
      const gate = series[`${role}_gate`] as (string | null)[]
      const line = c.addSeries(
        LineSeries,
        { color, lineWidth: 2, lastValueVisible: false, priceLineVisible: false, visible: !hidden.value.has(code) },
        pane,
      )
      line.setData(
        times.map((time, i): LineData<Time> | WhitespaceData<Time> =>
          raw[i] === null || raw[i] === undefined
            ? { time }
            : { time, value: raw[i] as number, color: gate[i] === "pass" ? color : fade(color) },
        ),
      )
      return line
    })
    const marks: SeriesMarker<Time>[] = []
    // A long window marks only the day a code becomes target/held (a mark per day would bury the lines
    // and slow the chart); the hover table still shows every day.
    const sparse = sparseMarkers.value
    const mark = (on: readonly unknown[], i: number): boolean =>
      Boolean(on[i]) && (!sparse || !on[i - 1])
    times.forEach((time, i) => {
      if (mark(series.target, i)) marks.push({ time, position: "aboveBar", shape: "circle", color, size: 0.6 })
      if (mark(series.held, i)) marks.push({ time, position: "belowBar", shape: "square", color, size: 0.6 })
    })
    const markers = lines[0] ? createSeriesMarkers(lines[0], hidden.value.has(code) ? [] : marks) : null
    perCode.set(code, { lines, markers })
    markerCache.set(code, marks)
  })
  const panes = c.panes()
  if (panes.length > 1) panes[1].setHeight(Math.round((host.value?.clientHeight ?? 420) * 0.4))
  c.timeScale().fitContent()
}

function toggle(code: string): void {
  const next = new Set(hidden.value)
  if (next.has(code)) next.delete(code)
  else next.add(code)
  hidden.value = next
  const entry = perCode.get(code)
  if (!entry) return
  const visible = !next.has(code)
  for (const line of entry.lines) line.applyOptions({ visible })
  entry.markers?.setMarkers(visible ? markerCache.get(code) ?? [] : [])
}

watch([chart, () => props.replay, () => props.preset], render)
</script>

<template>
  <div class="space-y-2">
    <div class="flex flex-wrap items-center gap-3 text-xs">
      <span class="text-gray-500"><template v-for="(label, i) in roleLabels" :key="i">{{ i ? "　" : "" }}{{ paneName(i) }}：{{ label }}</template>（门控前原始分）</span>
      <span class="text-gray-400">
        {{ sparseMarkers ? "● 转为目标日　■ 转为持有日（区间较长，仅标进入日；悬浮逐日显示）" : "● 当日目标　■ 当日持有" }}　淡色 = 未通过门控　虚线 = 门控阈值
      </span>
      <span v-if="replay.synthesized_last_day" class="rounded bg-purple-100 px-1.5 py-0.5 text-purple-700">
        最后一日 {{ replay.as_of }} 为盘中合成（截至 {{ replay.cutoff }}）
      </span>
      <span v-if="selectedDate" class="ml-auto text-gray-600">选中：{{ selectedDate }}</span>
    </div>
    <div class="relative">
      <div ref="host" class="h-[26rem] w-full" @mouseleave="hover = null" />
      <div
        v-if="hover && hover.rows.length"
        class="pointer-events-none absolute z-10 rounded border border-gray-200 bg-white/95 px-2 py-1.5 text-xs shadow-md"
        :style="{
          top: `${Math.max(hover.y - 20, 0)}px`,
          ...(hover.flip ? { right: `calc(100% - ${hover.x - 16}px)` } : { left: `${hover.x + 16}px` }),
        }"
      >
        <p class="mb-1 font-medium text-gray-700">{{ hover.date }}</p>
        <table>
          <thead class="text-gray-400">
            <tr>
              <th class="pr-2 text-left font-normal">标的</th>
              <th v-for="label in roleLabels" :key="label" class="px-1 text-right font-normal">{{ label }}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in hover.rows" :key="r.code">
              <td class="whitespace-nowrap pr-2">
                <span class="mr-1 inline-block h-2 w-2 rounded-sm" :style="{ backgroundColor: r.color }" />
                <span class="font-mono">{{ r.code }}</span> {{ r.name }}
              </td>
              <td
                v-for="(value, j) in r.raw"
                :key="j"
                class="px-1 text-right tabular-nums"
                :class="value === null ? 'text-gray-300' : r.passed[j] ? 'text-gray-800' : 'text-gray-400'"
              >
                {{ value === null ? "—" : fmtNum(value, 3) }}
              </td>
              <td class="whitespace-nowrap pl-1 text-gray-500">{{ r.target ? "●" : "" }}{{ r.held ? "■" : "" }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
    <div class="flex flex-wrap gap-2 text-xs">
      <button
        v-for="item in legend"
        :key="item.code"
        type="button"
        class="flex items-center gap-1 rounded border px-2 py-0.5"
        :class="hidden.has(item.code) ? 'border-gray-200 text-gray-400' : 'border-gray-300 text-gray-700'"
        @click="toggle(item.code)"
      >
        <span class="inline-block h-2 w-3 rounded-sm" :style="{ backgroundColor: hidden.has(item.code) ? '#e5e7eb' : item.color }" />
        {{ item.code }} {{ item.name }}
      </button>
    </div>
  </div>
</template>
