<script setup lang="ts">
import { ref, reactive, computed, watch, onMounted, onBeforeUnmount } from "vue"
import { storeToRefs } from "pinia"
import KlineChartCell from "./KlineChartCell.vue"
import KlineModal from "./KlineModal.vue"
import IndicatorControls from "./IndicatorControls.vue"
import { ALL_INTERVALS } from "./intervals"
import { klinePayloadsBatch, type BatchImageItem } from "../../api/kline"
import type { ChartPayload } from "./types"
import { useChartPrefsStore } from "../../stores/chartPrefs"

// A batch "image wall" of candlestick charts, one per screened instrument. The
// server returns lightweight chart payloads (OHLC + indicators) and each cell
// renders locally with lightweight-charts, so the wall has no server-side
// matplotlib cost; clicking a cell opens the full interactive single-symbol
// modal. Indicator settings are the shared global chartPrefs, so the wall and
// the interactive chart stay visually identical.
const props = defineProps<{
  title: string
  items: { code: string; name: string; market?: string }[]
}>()

const emit = defineEmits<{ close: [] }>()

const prefs = useChartPrefsStore()
const { config } = storeToRefs(prefs)
const showSettings = ref(false)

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
const gridColumns = computed(() =>
  cols.value > 0
    ? `repeat(${cols.value}, minmax(0, 1fr))`
    : "repeat(auto-fill, minmax(280px, 1fr))",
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
const detail = ref<{ code: string; name: string; market?: string } | null>(null)

function onEsc(e: KeyboardEvent) {
  if (e.key !== "Escape") return
  if (detail.value) detail.value = null
  else emit("close")
}
onMounted(() => window.addEventListener("keydown", onEsc))
onBeforeUnmount(() => {
  window.removeEventListener("keydown", onEsc)
  if (configTimer) clearTimeout(configTimer)
  if (flushTimer) clearTimeout(flushTimer)
})
</script>

<template>
  <div class="fixed inset-0 z-50 flex flex-col bg-white">
    <!-- Header -->
    <header class="relative z-30 flex items-center gap-4 border-b border-gray-200 px-5 py-3">
      <h2 class="text-lg font-semibold text-gray-800">
        {{ title }}
        <span class="ml-2 text-sm font-normal text-gray-400">{{ items.length }} 只</span>
      </h2>

      <!-- Interval (single select) -->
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

      <!-- Columns per row -->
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

      <!-- Settings toggle -->
      <button
        type="button"
        class="ml-auto flex h-8 w-8 items-center justify-center rounded border border-gray-200 text-gray-600 hover:bg-gray-50"
        title="指标设置"
        @click="showSettings = !showSettings"
      >
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="h-4 w-4">
          <circle cx="12" cy="12" r="3" />
          <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
        </svg>
      </button>

      <!-- Close -->
      <button
        type="button"
        class="flex h-8 w-8 items-center justify-center rounded text-gray-400 hover:bg-gray-100 hover:text-gray-600"
        @click="emit('close')"
      >✕</button>
    </header>

    <!-- Body -->
    <div class="min-h-0 flex-1 overflow-y-auto p-4">
      <p v-if="!items.length" class="py-10 text-center text-sm text-gray-400">没有可显示的标的。</p>
      <div
        v-else
        class="grid gap-4"
        :style="{ gridTemplateColumns: gridColumns }"
      >
        <KlineChartCell
          v-for="it in items"
          :key="it.code"
          :code="it.code"
          :name="it.name"
          :payload="payloads[it.code]"
          :failed="!!failed[it.code]"
          :version="version"
          @visible="onVisible"
          @open="detail = { code: it.code, name: it.name, market: it.market }"
        />
      </div>
    </div>

    <!-- Settings panel (fixed right) -->
    <div
      v-if="showSettings"
      class="fixed right-0 top-[57px] bottom-0 z-40 w-64 overflow-y-auto border-l border-gray-200 bg-white p-4 shadow-lg"
    >
      <div class="mb-3 flex items-center justify-between">
        <p class="text-sm font-semibold text-gray-700">指标设置</p>
        <button type="button" class="text-gray-400 hover:text-gray-600" @click="showSettings = false">✕</button>
      </div>
      <IndicatorControls :config="config" />
    </div>

    <!-- Detail: interactive single-symbol modal on top -->
    <KlineModal
      v-if="detail"
      :symbol="detail.code"
      :name="detail.name"
      :market="detail.market"
      @close="detail = null"
    />
  </div>
</template>
