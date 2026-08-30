<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from "vue"
import KLineChart from "../components/chart/KLineChart.vue"
import IndicatorControls from "../components/chart/IndicatorControls.vue"
import type { ChartEngine, VisibleRange, RangeStats } from "../components/chart/types"
import { klineImageUrl } from "../api/kline"
import {
  getRsMapping,
  listRsBenchmarks,
  setDefaultBenchmark,
  type RsBenchmarkItem,
} from "../api/relativeStrength"
import { useKline } from "../composables/useKline"
import { toDateString } from "../components/chart/types"

const SYMBOL = "588000"
const SYMBOL_TYPE = "cn_stock"

const { config, payload, loading, error, load } = useKline(SYMBOL)
const showImage = ref(false)
const engine = ref<ChartEngine>("lightweight")

const settingsOpen = ref(false)
const settingsRoot = ref<HTMLElement | null>(null)

const rangeStats = ref<RangeStats | null>(null)

// RS selector state: the catalogue plus the stock's persisted default
// benchmark (empty until first materialized — the UI then falls back to the
// server-side default resolution, i.e. no explicit benchmark list).
const rsBenchmarks = ref<RsBenchmarkItem[]>([])
const rsDefault = ref<string | null>(null)

async function loadRsContext(): Promise<void> {
  try {
    rsBenchmarks.value = await listRsBenchmarks()
    const mapping = await getRsMapping(SYMBOL_TYPE, SYMBOL)
    rsDefault.value = mapping.find((m) => m.is_default)?.code ?? null
  } catch {
    // The pane still works without the selector metadata; the request simply
    // runs on server default resolution.
  }
}

async function onSetDefault(code: string): Promise<void> {
  try {
    await setDefaultBenchmark(SYMBOL_TYPE, SYMBOL, code)
    rsDefault.value = code
  } catch {
    // Non-persistent default is a degradation, not a failure of the chart.
  }
}

function computeRangeStats(from: string, to: string): RangeStats | null {
  if (!payload.value) return null
  const dates = payload.value.dates.map(toDateString)
  const startIdx = dates.indexOf(from)
  const endIdx = dates.indexOf(to)
  if (startIdx < 0 || endIdx < 0 || startIdx > endIdx) return null

  const closes = payload.value.close.slice(startIdx, endIdx + 1)
  const highs = payload.value.high.slice(startIdx, endIdx + 1)
  const lows = payload.value.low.slice(startIdx, endIdx + 1)
  const volumes = payload.value.volume.slice(startIdx, endIdx + 1)

  const firstClose = closes[0]
  const lastClose = closes[closes.length - 1]
  const high = Math.max(...highs)
  const low = Math.min(...lows)
  const changePct = firstClose ? ((lastClose - firstClose) / firstClose) * 100 : 0
  const amplitudePct = low ? ((high - low) / low) * 100 : 0
  const avgPrice = closes.reduce((a, b) => a + b, 0) / closes.length
  const totalVolume = volumes.reduce((a, b) => a + b, 0)

  return {
    start: from,
    end: to,
    count: closes.length,
    change_percent: Math.round(changePct * 10000) / 10000,
    amplitude_percent: Math.round(amplitudePct * 10000) / 10000,
    average_price: Math.round(avgPrice * 1000000) / 1000000,
    total_volume: totalVolume,
    high,
    low,
  }
}

function onRangeSelect(range: VisibleRange): void {
  if (!range.from || !range.to) {
    rangeStats.value = null
    return
  }
  rangeStats.value = computeRangeStats(range.from, range.to)
}

function onDocClick(event: MouseEvent): void {
  if (!settingsOpen.value) return
  if (settingsRoot.value && !settingsRoot.value.contains(event.target as Node)) {
    settingsOpen.value = false
  }
}

onMounted(() => {
  load()
  loadRsContext()
  document.addEventListener("click", onDocClick)
})

onBeforeUnmount(() => document.removeEventListener("click", onDocClick))
</script>

<template>
  <div class="space-y-4">
    <div class="flex items-center justify-between">
      <h1 class="text-2xl font-bold text-gray-900">K 线图 · {{ SYMBOL }}</h1>
      <div class="flex items-center gap-3">
        <span v-if="loading" class="text-sm text-gray-400">加载中...</span>
        <span v-if="error" class="text-sm text-red-600">{{ error }}</span>
        <button
          type="button"
          class="rounded bg-gray-100 px-3 py-1 text-sm font-medium text-gray-700 hover:bg-gray-200"
          @click="showImage = !showImage"
        >
          {{ showImage ? "交互图" : "静态图" }}
        </button>
      </div>
    </div>

    <div>
      <div class="relative rounded-lg border border-gray-200 bg-white p-4">
        <div ref="settingsRoot" class="absolute left-3 top-3 z-20">
          <button
            type="button"
            class="flex h-8 w-8 items-center justify-center rounded border border-gray-200 bg-white text-gray-600 shadow-sm hover:bg-gray-50"
            title="图表设置"
            @click="settingsOpen = !settingsOpen"
          >
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="h-4 w-4">
              <circle cx="12" cy="12" r="3" />
              <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
            </svg>
          </button>

          <div
            v-if="settingsOpen"
            class="absolute left-0 mt-2 max-h-[28rem] w-72 space-y-4 overflow-y-auto rounded-lg border border-gray-200 bg-white p-4 shadow-lg"
          >
            <div class="space-y-2">
              <p class="text-sm font-medium text-gray-700">渲染引擎</p>
              <div class="flex gap-1">
                <button
                  type="button"
                  :class="['flex-1 rounded px-2 py-1 text-xs font-medium', engine === 'echarts' ? 'bg-blue-600 text-white' : 'bg-gray-100 text-gray-600 hover:bg-gray-200']"
                  @click="engine = 'echarts'"
                >ECharts</button>
                <button
                  type="button"
                  :class="['flex-1 rounded px-2 py-1 text-xs font-medium', engine === 'lightweight' ? 'bg-blue-600 text-white' : 'bg-gray-100 text-gray-600 hover:bg-gray-200']"
                  @click="engine = 'lightweight'"
                >Lightweight</button>
              </div>
            </div>

            <div class="border-t border-gray-100 pt-3">
              <IndicatorControls
                :config="config"
                :benchmarks="rsBenchmarks"
                :default-benchmark="rsDefault ?? undefined"
                @set-default="onSetDefault"
              />
            </div>
          </div>
        </div>

        <img
          v-if="showImage"
          :src="klineImageUrl(SYMBOL, config.volume)"
          alt="K 线静态图"
          class="w-full"
        />
        <KLineChart
          v-else
          v-model:engine="engine"
          :payload="payload"
          @visible-range-change="onRangeSelect"
        />
      </div>
    </div>
  </div>
</template>
