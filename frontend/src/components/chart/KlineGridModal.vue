<script setup lang="ts">
import { ref, reactive, computed, watch, onMounted, onBeforeUnmount } from "vue"
import { storeToRefs } from "pinia"
import KlineChartCell from "./KlineChartCell.vue"
import KlineModal from "./KlineModal.vue"
import IndicatorControls from "./IndicatorControls.vue"
import { ALL_INTERVALS } from "./intervals"
import { klinePayloadsBatch, type BatchImageItem } from "../../api/kline"
import type { ChartPayload } from "./types"
import { type InstrumentType } from "../../api/instruments"
import { useChartPrefsStore } from "../../stores/chartPrefs"

// A batch "image wall" of candlestick charts, one per screened instrument. The
// server returns lightweight chart payloads (OHLC + indicators) and each cell
// renders locally with lightweight-charts, so the wall has no server-side
// matplotlib cost; clicking a cell opens the full interactive single-symbol
// modal. Indicator settings are the shared global chartPrefs, so the wall and
// the interactive chart stay visually identical.
type WallItem = { code: string; name: string; market?: string }
const props = defineProps<{
  title: string
  items: WallItem[]
  // Instrument type of the wall's symbols; forwarded to the detail chart so its
  // 加入分组 control appears for groupable types.
  type?: InstrumentType
  // Opt-in: ETF / 板块 walls set this so each detail chart shows the 成分股
  // button (individual stocks/futures have no constituents, so it stays off).
  showConstituents?: boolean
  // The parent's ConstituentDialog (opened via that button) is a higher overlay
  // that owns its own keys; suppress our Escape/detail handling while it's open
  // so one Escape peels only the dialog and returns to the chart.
  overlayOpen?: boolean
}>()

const emit = defineEmits<{ close: []; constituents: [WallItem] }>()

const prefs = useChartPrefsStore()
const { config } = storeToRefs(prefs)
const showSettings = ref(false)
// On narrow screens the interval / column / settings controls collapse into a
// second toolbar row, toggled by a single "筛选" button, instead of forcing all
// nine interval chips + column options onto one wrap-heavy row that eats half
// the viewport.
const toolbarOpen = ref(false)

// Interval and column count are persisted view preferences (chartPrefs), so the
// wall reopens with the same layout the user last chose.
const { gridInterval: interval, gridCols: cols } = storeToRefs(prefs)
const intervalStart = computed(
  () => ALL_INTERVALS.find((iv) => iv.value === interval.value)?.start ?? "-1y",
)

// Columns per row. 0 = auto-fill (responsive); a fixed number forces that many
// columns so the user can trade off chart size vs how many fit on screen.
const COL_OPTIONS = [
  { label: "自动", value: 0 },
  { label: "2", value: 2 },
  { label: "3", value: 3 },
  { label: "4", value: 4 },
  { label: "6", value: 6 },
]
// Auto-mode column count tracks the body width so a phone shows 2 compact
// columns (one tall card per row wastes a wall of thumbnails), a tablet 3, a
// desktop 4+. A fixed cols value overrides this. We read the container width
// via a ResizeObserver instead of window width so it follows the actual chart
// area (e.g. side-by-side tablet split views).
const bodyWidth = ref(0)
const gridBody = ref<HTMLElement | null>(null)
let resizeObserver: ResizeObserver | null = null
function autoColsFor(width: number): number {
  if (width >= 1200) return 4
  if (width >= 860) return 3
  if (width >= 520) return 2
  return 1 // phones: one wide, readable chart per row; the card is short so
  // the wall stays dense without shrinking candles to noise.
}
const effectiveCols = computed(() =>
  cols.value > 0 ? cols.value : autoColsFor(bodyWidth.value),
)
const gridColumns = computed(() => `repeat(${effectiveCols.value}, minmax(0, 1fr))`)

// Short summaries for the collapsed mobile toolbar toggle button.
const intervalLabel = computed(
  () => ALL_INTERVALS.find((iv) => iv.value === interval.value)?.label ?? "周期",
)
const colsLabel = computed(() =>
  cols.value > 0 ? `${cols.value}列` : "自动",
)

// Cells reload when this token changes. Bump on interval switch immediately and
// on indicator edits after a short debounce so dragging a value doesn't spam the
// payload endpoint.
const version = ref(0)
watch(interval, () => version.value++)

let configTimer: ReturnType<typeof setTimeout> | null = null
watch(
  config,
  () => {
    if (configTimer) clearTimeout(configTimer)
    configTimer = setTimeout(() => version.value++, 400)
  },
  { deep: true },
)

// --- Batch payload loader -----------------------------------------------
// Cells report when they scroll into view; we coalesce those codes into a few
// chunked, concurrency-limited batch requests instead of one HTTP round-trip
// per cell. Results (chart payloads) are pushed back to cells via the maps below.
const payloads = reactive<Record<string, ChartPayload>>({})
const failed = reactive<Record<string, boolean>>({})
const requested = new Set<string>() // codes already queued/fetched (dedupe)
const pending = new Set<string>() // codes waiting for the next flush
const queue: string[][] = [] // chunks waiting for a free request slot
let flushTimer: ReturnType<typeof setTimeout> | null = null
let active = 0 // in-flight batch requests
let gen = 0 // bumped on reset; stale responses are ignored
const CHUNK = 20 // symbols per batch request (client renders locally, so larger chunks cut round-trips)
const MAX_CONCURRENT = 3 // simultaneous batch requests

const marketByCode = computed(() => {
  const m = new Map<string, string | undefined>()
  for (const it of props.items) m.set(it.code, it.market)
  return m
})

function onVisible(code: string) {
  if (requested.has(code)) return
  requested.add(code)
  pending.add(code)
  if (!flushTimer) flushTimer = setTimeout(flush, 60)
}

function flush() {
  flushTimer = null
  if (!pending.size) return
  const codes = [...pending]
  pending.clear()
  for (let i = 0; i < codes.length; i += CHUNK) queue.push(codes.slice(i, i + CHUNK))
  pump()
}

function pump() {
  while (active < MAX_CONCURRENT && queue.length) {
    const chunk = queue.shift()!
    active++
    runChunk(chunk).finally(() => {
      active--
      pump()
    })
  }
}

async function runChunk(codes: string[]) {
  const myGen = gen
  const batchItems: BatchImageItem[] = codes.map((c) => ({
    code: c,
    market: marketByCode.value.get(c),
  }))
  try {
    const map = await klinePayloadsBatch(batchItems, config.value, interval.value, intervalStart.value)
    if (myGen !== gen) return // a reset happened while in flight
    for (const c of codes) {
      if (map[c]) payloads[c] = map[c]
      else failed[c] = true
    }
  } catch {
    if (myGen !== gen) return
    for (const c of codes) failed[c] = true
  }
}

// On interval/indicator change, drop cached payloads and re-request whatever is
// visible (cells re-emit `visible` because they watch `version` too).
function resetLoader() {
  gen++
  if (flushTimer) {
    clearTimeout(flushTimer)
    flushTimer = null
  }
  queue.length = 0
  pending.clear()
  requested.clear()
  for (const k of Object.keys(payloads)) delete payloads[k]
  for (const k of Object.keys(failed)) delete failed[k]
}
watch(version, resetLoader)

// Detail view: clicking a cell opens the existing interactive modal on top.
// The wall's ordered `items` is the navigation context, so the detail is an
// index (not a lone symbol) — A/D and ←/→ step to the neighbouring instrument.
// KlineModal already owns the keyboard handling and position indicator; we just
// feed it has-prev/has-next/position and step the index on its prev/next emits.
const detailIndex = ref<number | null>(null)
const detailItem = computed(() =>
  detailIndex.value !== null ? props.items[detailIndex.value] ?? null : null,
)
function detailPrev() {
  if (detailIndex.value !== null && detailIndex.value > 0) detailIndex.value--
}
function detailNext() {
  if (detailIndex.value !== null && detailIndex.value < props.items.length - 1)
    detailIndex.value++
}
function openConstituents() {
  if (detailItem.value) emit("constituents", detailItem.value)
}

function onEsc(e: KeyboardEvent) {
  if (e.key !== "Escape") return
  // While the parent's constituents overlay is open, let it handle Escape.
  if (props.overlayOpen) return
  // Peel one layer per press: first close the detail, then the wall.
  if (detailIndex.value !== null) detailIndex.value = null
  else emit("close")
}
onMounted(() => {
  window.addEventListener("keydown", onEsc)
  if (gridBody.value) {
    bodyWidth.value = gridBody.value.clientWidth
    resizeObserver = new ResizeObserver((entries) => {
      for (const e of entries) bodyWidth.value = e.contentRect.width
    })
    resizeObserver.observe(gridBody.value)
  }
})
onBeforeUnmount(() => {
  window.removeEventListener("keydown", onEsc)
  if (configTimer) clearTimeout(configTimer)
  if (flushTimer) clearTimeout(flushTimer)
  resizeObserver?.disconnect()
})
</script>

<template>
  <div class="fixed inset-0 z-50 flex flex-col bg-white">
    <!-- Header (title + actions; toolbar is a separate row below). -->
    <header class="relative z-30 flex items-center gap-2 border-b border-gray-200 px-3 py-2 md:gap-4 md:px-5 md:py-3">
      <h2 class="min-w-0 truncate text-base font-semibold text-gray-800 md:text-lg">
        {{ title }}
        <span class="ml-1.5 text-sm font-normal text-gray-400 md:ml-2">{{ items.length }} 只</span>
      </h2>

      <!-- Desktop controls live inline on the header row. -->
      <div class="hidden flex-1 items-center gap-4 md:flex">
        <div class="flex flex-wrap gap-1">
          <button
            v-for="iv in ALL_INTERVALS"
            :key="iv.value"
            type="button"
            class="rounded px-2.5 py-1 text-xs font-medium transition"
            :class="interval === iv.value
              ? 'bg-blue-600 text-white'
              : 'bg-gray-100 text-gray-600 hover:bg-gray-200'"
            @click="interval = iv.value"
          >{{ iv.label }}</button>
        </div>

        <div class="flex items-center gap-1">
          <span class="text-xs text-gray-400">列</span>
          <button
            v-for="opt in COL_OPTIONS"
            :key="opt.value"
            type="button"
            class="rounded px-2 py-1 text-xs font-medium transition"
            :class="cols === opt.value
              ? 'bg-gray-700 text-white'
              : 'bg-gray-100 text-gray-600 hover:bg-gray-200'"
            @click="cols = opt.value"
          >{{ opt.label }}</button>
        </div>
      </div>

      <div class="ml-auto flex items-center gap-1.5 md:gap-2">
        <!-- Desktop settings toggle (mobile uses the bottom-sheet below). -->
        <button
          type="button"
          class="hidden h-9 w-9 items-center justify-center rounded border border-gray-200 text-gray-600 hover:bg-gray-50 md:flex"
          title="指标设置"
          @click="showSettings = !showSettings"
        >
          <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="h-4 w-4">
            <circle cx="12" cy="12" r="3" />
            <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
          </svg>
        </button>

        <!-- Mobile toolbar toggle (interval + columns + settings). -->
        <button
          type="button"
          class="flex h-9 items-center gap-1.5 rounded border border-gray-200 px-3 text-sm text-gray-600 hover:bg-gray-50 md:hidden"
          :class="toolbarOpen ? 'bg-gray-100' : ''"
          @click="toolbarOpen = !toolbarOpen"
        >
          <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="h-4 w-4">
            <path d="M4 6h16M4 12h16M4 18h16" />
          </svg>
          <span>{{ intervalLabel }} · {{ colsLabel }}</span>
        </button>

        <!-- Close -->
        <button
          type="button"
          class="flex h-9 w-9 items-center justify-center rounded text-gray-400 hover:bg-gray-100 hover:text-gray-600"
          @click="emit('close')"
        >✕</button>
      </div>
    </header>

    <!-- Mobile toolbar row: horizontally scrollable chips, no wrap. -->
    <div
      v-if="toolbarOpen"
      class="z-20 flex items-center gap-2 overflow-x-auto border-b border-gray-200 bg-gray-50 px-3 py-2 md:hidden"
      style="-webkit-overflow-scrolling: touch"
    >
      <div class="flex shrink-0 items-center gap-1">
        <button
          v-for="iv in ALL_INTERVALS"
          :key="iv.value"
          type="button"
          class="shrink-0 rounded-full px-3 py-1.5 text-xs font-medium transition"
          :class="interval === iv.value
            ? 'bg-blue-600 text-white'
            : 'bg-white text-gray-600 ring-1 ring-gray-200'"
          @click="interval = iv.value"
        >{{ iv.label }}</button>
      </div>
      <span class="h-5 w-px shrink-0 bg-gray-300" />
      <div class="flex shrink-0 items-center gap-1">
        <span class="shrink-0 text-xs text-gray-400">列</span>
        <button
          v-for="opt in COL_OPTIONS"
          :key="opt.value"
          type="button"
          class="shrink-0 rounded-full px-3 py-1.5 text-xs font-medium transition"
          :class="cols === opt.value
            ? 'bg-gray-700 text-white'
            : 'bg-white text-gray-600 ring-1 ring-gray-200'"
          @click="cols = opt.value"
        >{{ opt.label }}</button>
      </div>
      <span class="h-5 w-px shrink-0 bg-gray-300" />
      <button
        type="button"
        class="flex shrink-0 items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-medium text-gray-600 ring-1 ring-gray-200"
        @click="showSettings = true; toolbarOpen = false"
      >
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="h-3.5 w-3.5">
          <circle cx="12" cy="12" r="3" />
          <path d="M19.4 12.9a7.6 7.6 0 0 0 0-1.8l1.9-1.5-1.9-3.2-2.3.9a7.6 7.6 0 0 0-1.5-.9l-.4-2.4h-3.6l-.4 2.4a7.6 7.6 0 0 0-1.5.9l-2.3-.9-1.9 3.2 1.9 1.5a7.6 7.6 0 0 0 0 1.8l-1.9 1.5 1.9 3.2 2.3-.9a7.6 7.6 0 0 0 1.5.9l.4 2.4h3.6l.4-2.4a7.6 7.6 0 0 0 1.5-.9l2.3.9 1.9-3.2z" />
        </svg>
        指标
      </button>
    </div>

    <!-- Body -->
    <div ref="gridBody" class="min-h-0 flex-1 overflow-y-auto p-3 md:p-4">
      <p v-if="!items.length" class="py-10 text-center text-sm text-gray-400">没有可显示的标的。</p>
      <div
        v-else
        class="grid gap-2 md:gap-4"
        :style="{ gridTemplateColumns: gridColumns }"
      >
        <KlineChartCell
          v-for="(it, i) in items"
          :key="it.code"
          :code="it.code"
          :name="it.name"
          :payload="payloads[it.code]"
          :failed="!!failed[it.code]"
          :version="version"
          @visible="onVisible"
          @open="detailIndex = i"
        />
      </div>
    </div>

    <!-- Settings: right rail on desktop, bottom sheet on mobile. Both panels are
         positioned `fixed` to the viewport (the modal root has no transform, so
         fixed resolves against the viewport). The previous `md:inset-auto`
         wrapper collapsed to zero size on desktop, leaving the rail invisible —
         hence "clicking the settings button did nothing". -->
    <template v-if="showSettings">
      <!-- Mobile backdrop closes the sheet on tap (desktop rail has none). -->
      <div class="fixed inset-0 z-40 bg-black/30 md:hidden" @click="showSettings = false" />

      <div
        class="fixed bottom-0 left-0 right-0 z-40 max-h-[70vh] overflow-y-auto rounded-t-xl border-t border-gray-200 bg-white p-4 shadow-lg md:bottom-0 md:left-auto md:right-0 md:top-0 md:max-h-none md:w-72 md:rounded-none md:border-l md:border-t-0 md:shadow-xl"
      >
        <div class="mb-3 flex items-center justify-between">
          <p class="text-sm font-semibold text-gray-700">指标设置</p>
          <button
            type="button"
            class="flex h-8 w-8 items-center justify-center rounded text-gray-400 hover:bg-gray-100 hover:text-gray-600"
            @click="showSettings = false"
          >✕</button>
        </div>
        <IndicatorControls :config="config" />
      </div>
    </template>

    <!-- Detail: interactive single-symbol modal on top. Navigating (A/D, ←/→)
         steps detailIndex through the wall's items; :key remounts on symbol
         change so per-interval payload state re-initialises cleanly. -->
    <KlineModal
      v-if="detailItem && detailIndex !== null"
      :key="detailItem.code"
      :symbol="detailItem.code"
      :name="detailItem.name"
      :market="detailItem.market"
      :type="type"
      :position="items.length > 1 ? `${detailIndex + 1} / ${items.length}` : ''"
      :has-prev="detailIndex > 0"
      :has-next="detailIndex < items.length - 1"
      :show-constituents="showConstituents"
      :overlay-open="overlayOpen"
      @close="detailIndex = null"
      @prev="detailPrev"
      @next="detailNext"
      @constituents="openConstituents"
    />
  </div>
</template>
