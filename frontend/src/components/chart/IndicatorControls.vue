<script setup lang="ts">
import { DEFAULT_MA_COLORS, type IndicatorConfig } from "./types"

// `config` is the shared reactive indicator config (the chart prefs' copy in
// fields here flows back through the deep watchers (shared reactive state
// pattern), keeping this control panel purely presentational otherwise.
const props = defineProps<{ config: IndicatorConfig }>()

// Common-period ladder for the ＋ affordance; once every rung is taken,
// any free multiple of 5 (within the backend's le=1000 bound) does — the
// backend keys MA series by period (`ma_{period}`), so a duplicate period
// would collapse into one chart line instead of adding a new one.
const MA_PERIOD_LADDER = [5, 10, 20, 60, 120, 250]
const MAX_MA_LINES = 8

function freePeriod(used: Set<number>): number {
  for (let p = 5; p <= 1000; p += 5) if (!used.has(p)) return p
  return 1000
}

function addMa(): void {
  if (props.config.ma.length >= MAX_MA_LINES) return
  const usedPeriods = new Set(props.config.ma.map((m) => m.period))
  const period =
    MA_PERIOD_LADDER.find((p) => !usedPeriods.has(p)) ?? freePeriod(usedPeriods)
  const usedColors = new Set(props.config.ma.map((m) => m.color))
  const color =
    DEFAULT_MA_COLORS.find((c) => !usedColors.has(c)) ??
    DEFAULT_MA_COLORS[props.config.ma.length % DEFAULT_MA_COLORS.length]
  props.config.ma.push({ period, color, width: 1, enabled: true })
}

function removeMa(index: number): void {
  // Keep at least one line — an empty MA section renders a dead header.
  if (props.config.ma.length > 1) props.config.ma.splice(index, 1)
}
</script>

<template>
  <div class="space-y-4 text-sm">
    <div class="space-y-2">
      <p class="flex items-center gap-2 font-medium text-gray-700">
        均线 MA
        <button
          type="button"
          :disabled="config.ma.length >= MAX_MA_LINES"
          title="添加一条均线"
          class="h-5 w-5 rounded border border-gray-300 text-xs leading-none text-gray-500 hover:bg-gray-100 disabled:opacity-40"
          @click="addMa"
        >
          ＋
        </button>
      </p>
      <div
        v-for="(ma, i) in config.ma"
        :key="i"
        class="flex items-center gap-2"
      >
        <input v-model="ma.enabled" type="checkbox" class="h-4 w-4" />
        <span class="text-gray-500">周期</span>
        <input
          v-model.number="ma.period"
          type="number"
          min="1"
          max="1000"
          class="w-16 rounded border border-gray-300 px-1 py-0.5"
        />
        <input v-model="ma.color" type="color" class="h-6 w-8 rounded border" />
        <button
          v-if="config.ma.length > 1"
          type="button"
          title="删除这条均线"
          class="h-5 w-5 rounded border border-gray-300 text-xs leading-none text-gray-400 hover:bg-gray-100 hover:text-red-500"
          @click="removeMa(i)"
        >
          ✕
        </button>
      </div>
    </div>

    <div class="flex items-center gap-2">
      <input
        id="vol-toggle"
        v-model="config.volume"
        type="checkbox"
        class="h-4 w-4"
      />
      <label for="vol-toggle" class="font-medium text-gray-700">成交量</label>
    </div>

    <div class="space-y-2">
      <div class="flex items-center gap-2">
        <input v-model="config.boll.enabled" type="checkbox" class="h-4 w-4" />
        <label class="font-medium text-gray-700">布林带 BOLL</label>
      </div>
      <div v-if="config.boll.enabled" class="flex items-center gap-2 pl-6">
        <span class="text-gray-500">周期</span>
        <input
          v-model.number="config.boll.period"
          type="number"
          min="1"
          class="w-16 rounded border border-gray-300 px-1 py-0.5"
        />
        <span class="text-gray-500">倍数</span>
        <input
          v-model.number="config.boll.std"
          type="number"
          step="0.5"
          min="0.5"
          class="w-16 rounded border border-gray-300 px-1 py-0.5"
        />
      </div>
    </div>

    <div class="space-y-2">
      <div class="flex items-center gap-2">
        <input
          id="macd-toggle"
          v-model="config.macd.enabled"
          type="checkbox"
          class="h-4 w-4"
        />
        <label for="macd-toggle" class="font-medium text-gray-700">MACD</label>
      </div>
      <div v-if="config.macd.enabled" class="flex items-center gap-2 pl-6">
        <span class="text-gray-500">快</span>
        <input
          v-model.number="config.macd.fast"
          type="number"
          min="1"
          class="w-14 rounded border border-gray-300 px-1 py-0.5"
        />
        <span class="text-gray-500">慢</span>
        <input
          v-model.number="config.macd.slow"
          type="number"
          min="1"
          class="w-14 rounded border border-gray-300 px-1 py-0.5"
        />
        <span class="text-gray-500">信号</span>
        <input
          v-model.number="config.macd.signal"
          type="number"
          min="1"
          class="w-14 rounded border border-gray-300 px-1 py-0.5"
        />
      </div>
    </div>

    <div class="space-y-2 border-t border-gray-100 pt-3">
      <div class="flex items-center gap-2">
        <input
          id="rs-toggle"
          v-model="config.rs.enabled"
          type="checkbox"
          class="h-4 w-4"
        />
        <label for="rs-toggle" class="font-medium text-gray-700">相对强度 RS</label>
      </div>
    </div>

    <div class="flex items-center gap-2">
      <input
        id="trend-toggle"
        v-model="config.trend.enabled"
        type="checkbox"
        class="h-4 w-4"
      />
      <label for="trend-toggle" class="font-medium text-gray-700">趋势线</label>
    </div>
  </div>
</template>
