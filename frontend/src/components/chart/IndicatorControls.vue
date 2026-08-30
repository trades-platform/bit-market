<script setup lang="ts">
import { ref, watch } from "vue"
import type { IndicatorConfig } from "./types"
import type { RsBenchmarkItem } from "../../api/relativeStrength"

// `config` is the shared reactive object owned by `useKline`. Editing its nested
// fields here flows back through the composable's deep watcher (shared reactive
// state pattern), keeping this control panel purely presentational otherwise.
const props = defineProps<{
  config: IndicatorConfig
  /** Catalogue entries for the RS benchmark multi-select. */
  benchmarks?: RsBenchmarkItem[]
  /** The stock's current persisted default benchmark code, if any. */
  defaultBenchmark?: string
}>()

const emit = defineEmits<{
  /** Persist a new default benchmark for the viewed stock. */
  (e: "set-default", code: string): void
}>()

// Local draft for the default picker; follows the prop until the user edits.
const defaultDraft = ref(props.defaultBenchmark ?? "")
watch(
  () => props.defaultBenchmark,
  (code) => {
    defaultDraft.value = code ?? ""
  },
)
</script>

<template>
  <div class="space-y-4 text-sm">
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
      <p class="font-medium text-gray-700">均线 MA</p>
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
          class="w-16 rounded border border-gray-300 px-1 py-0.5"
        />
        <input v-model="ma.color" type="color" class="h-6 w-8 rounded border" />
      </div>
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
      <div v-if="config.rs.enabled" class="space-y-2 pl-6">
        <p class="text-xs text-gray-400">窗口 = 一年(自动：日260/周52/月12)。勾选基准指数；不勾选 = 使用该股票的默认基准。</p>
        <label
          v-for="b in benchmarks ?? []"
          :key="b.code"
          class="flex items-center gap-2"
          :class="{ 'opacity-50': !b.enabled }"
        >
          <input v-model="config.rs.benchmarks" type="checkbox" :value="b.code" class="h-4 w-4" />
          <span class="text-gray-600">{{ b.name }}</span>
          <span v-if="b.code === defaultBenchmark" class="text-xs text-blue-600">默认</span>
        </label>
        <div v-if="benchmarks?.length" class="flex items-center gap-2 pt-1">
          <select
            v-model="defaultDraft"
            class="flex-1 rounded border border-gray-300 px-1 py-0.5 text-xs"
          >
            <option v-for="b in benchmarks.filter((x) => x.enabled)" :key="b.code" :value="b.code">
              {{ b.name }}
            </option>
          </select>
          <button
            type="button"
            class="rounded bg-blue-600 px-2 py-1 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            :disabled="!defaultDraft || defaultDraft === defaultBenchmark"
            @click="emit('set-default', defaultDraft)"
          >
            设为默认
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
