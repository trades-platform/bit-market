<script setup lang="ts">
import { ref, watch, nextTick, computed, onMounted, onBeforeUnmount } from "vue"
import { storeToRefs } from "pinia"
import KLineChart from "./KLineChart.vue"
import IndicatorControls from "./IndicatorControls.vue"
import { getKlinePayload } from "../../api/kline"
import { type ChartEngine, type ChartPayload } from "./types"
import { ALL_INTERVALS, type IntervalDef } from "./intervals"
import { useChartPrefsStore } from "../../stores/chartPrefs"
const props = defineProps<{
  symbol: string
  name?: string
  market?: string
}>()

const emit = defineEmits<{ close: [] }>()

function onEsc(e: KeyboardEvent) {
  if (e.key === "Escape") emit("close")
}
onMounted(() => window.addEventListener("keydown", onEsc))
onBeforeUnmount(() => window.removeEventListener("keydown", onEsc))

// Persisted view preferences (intervals, indicator config, render engine) are
// the single source of truth. The store is seeded from localStorage on first
// use, so binding to it both restores prior settings and writes changes back.
const prefs = useChartPrefsStore()
const { intervals: selected, config, engine } = storeToRefs(prefs)
const showSettings = ref(false)

const ENGINE_OPTIONS: { label: string; value: ChartEngine }[] = [
  { label: "Lightweight", value: "lightweight" },
  { label: "ECharts", value: "echarts" },
]

// Per-interval data
const payloads = ref<Record<string, ChartPayload | null>>({})
const loadingKeys = ref<string[]>([])
const errors = ref<Record<string, string>>({})

const selectedIntervals = computed(() =>
  ALL_INTERVALS.filter((iv) => selected.value.includes(iv.value))
)

// The body is a 2-column grid: 1-2 intervals fit one row at full height; 3-4
// span two rows, so halving the height keeps both rows in the viewport; 5+
// add a third row that overflows into the scrollable body.
const chartHeight = computed(() =>
  selectedIntervals.value.length <= 2
    ? "calc(100vh - 160px)"
    : "calc((100vh - 180px) / 2)"
)

function toggleInterval(iv: IntervalDef) {
  const idx = selected.value.indexOf(iv.value)
  if (idx >= 0) {
    if (selected.value.length > 1) selected.value.splice(idx, 1)
  } else {
    selected.value.push(iv.value)
  }
}

async function loadInterval(iv: IntervalDef) {
  loadingKeys.value.push(iv.value)
  delete errors.value[iv.value]
  try {
    payloads.value[iv.value] = await getKlinePayload(props.symbol, config.value, iv.value, iv.start, props.market)
  } catch {
    errors.value[iv.value] = "加载失败"
  } finally {
    loadingKeys.value = loadingKeys.value.filter((k) => k !== iv.value)
  }
}

async function loadAll() {
  await Promise.all(selectedIntervals.value.map(loadInterval))
}

// Watch selected changes → load any interval that has no payload yet.
// Note: `selected` is mutated in place (push/splice), so a deep watcher gives
// the same reference for cur/prev. Diff against loaded payloads instead.
watch(selected, () => {
  selectedIntervals.value.forEach((iv) => {
    if (payloads.value[iv.value] == null && !loadingKeys.value.includes(iv.value)) {
      loadInterval(iv)
    }
  })
}, { deep: true })

// Watch config changes → reload all
watch(config, () => loadAll(), { deep: true })

// Initial load
watch(() => props.symbol, () => {
  payloads.value = {}
  nextTick(() => loadAll())
}, { immediate: true })
</script>

<template>
  <div class="fixed inset-0 z-50 flex flex-col bg-white">
    <!-- Header -->
    <header class="relative z-30 flex items-center gap-4 border-b border-gray-200 px-5 py-3">
      <h2 class="text-lg font-semibold text-gray-800">
        {{ name || symbol }}
        <span v-if="name" class="ml-2 text-sm font-normal text-gray-400">{{ symbol }}</span>
      </h2>

      <!-- Interval toggles -->
      <div class="flex flex-wrap gap-1">
        <button
          v-for="iv in ALL_INTERVALS"
          :key="iv.value"
          type="button"
          class="rounded px-2.5 py-1 text-xs font-medium transition"
          :class="selected.includes(iv.value)
            ? 'bg-blue-600 text-white'
            : 'bg-gray-100 text-gray-600 hover:bg-gray-200'"
          @click="toggleInterval(iv)"
        >{{ iv.label }}</button>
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
      <div
        :class="selectedIntervals.length > 1 ? 'grid gap-4' : ''"
        :style="selectedIntervals.length > 1 ? `grid-template-columns: repeat(${Math.min(selectedIntervals.length, 2)}, 1fr)` : ''"
      >
        <div
          v-for="iv in selectedIntervals"
          :key="iv.value"
          class="overflow-hidden rounded-lg border border-gray-200"
          style="isolation: isolate; transform: translateZ(0)"
        >
          <div class="border-b border-gray-100 px-3 py-1.5 text-xs font-medium text-gray-500">
            {{ iv.label }}
          </div>
          <div v-if="loadingKeys.includes(iv.value)" class="flex items-center justify-center text-gray-400" :style="{ height: chartHeight }">加载中…</div>
          <div v-else-if="errors[iv.value]" class="flex items-center justify-center text-red-500" :style="{ height: chartHeight }">{{ errors[iv.value] }}</div>
          <KLineChart
            v-else
            :payload="payloads[iv.value] ?? null"
            :height="chartHeight"
            :engine="engine"
          />
        </div>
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

      <!-- Render engine -->
      <div class="mb-4">
        <p class="mb-1.5 text-xs font-medium text-gray-500">渲染引擎</p>
        <div class="flex gap-1">
          <button
            v-for="opt in ENGINE_OPTIONS"
            :key="opt.value"
            type="button"
            class="flex-1 rounded px-2 py-1 text-xs font-medium transition"
            :class="engine === opt.value
              ? 'bg-blue-600 text-white'
              : 'bg-gray-100 text-gray-600 hover:bg-gray-200'"
            @click="engine = opt.value"
          >{{ opt.label }}</button>
        </div>
      </div>

      <IndicatorControls :config="config" />

      <!-- Reset preferences -->
      <button
        type="button"
        class="mt-4 w-full rounded border border-gray-200 px-3 py-1.5 text-xs font-medium text-gray-600 hover:bg-gray-50"
        @click="prefs.reset()"
      >恢复默认设置</button>
    </div>
  </div>
</template>
