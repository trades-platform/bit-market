<script setup lang="ts">
import type { ScreenerDescriptor, FrequencyOption, ScreenerParamSpec } from "../../api/screening"
import type { ScreenPreset } from "../../api/screeningPresets"
import type { Condition } from "../../composables/useConditionBuilder"
import ScreenPresetBar from "./ScreenPresetBar.vue"
import { useLiveQuoteToggle } from "../../composables/useLiveQuoteToggle"

// The shared screening conditions dialog used by every 指标筛选 page
// (A股/港股/美股, 期货, ETF, 板块) and the 成分股 explorer. The scope picker
// (market / group / category) differs per page and is supplied via the default
// slot; everything below it — quick-select presets and the indicator × period ×
// range builder — is common. Presets are optional: pass `enablePresets=false`
// to hide the quick-select bar for scopes without a preset backing.
const props = withDefaults(
  defineProps<{
    conditions: Condition[]
    screeners: ScreenerDescriptor[]
    frequencies: FrequencyOption[]
    presets?: ScreenPreset[]
    presetLoadError?: string
    canRun?: boolean
    presetWarnings?: string[]
    presetFullyInvalid?: boolean
    enablePresets?: boolean
    // When true, show the shared "latest price" toggle at the bottom of the dialog.
    showLiveQuotes?: boolean
    // Builder helpers, supplied by the page's useConditionBuilder instance.
    screenerParams: (name: string) => ScreenerParamSpec[]
    isMultiFreq: (name: string) => boolean
    multiFreqLabel: (name: string) => string
    addCondition: () => void
    removeCondition: (id: number) => void
    changeScreener: (cond: Condition, name: string) => void
    addPeriod: (cond: Condition) => void
    removePeriod: (cond: Condition, id: number) => void
  }>(),
  {
    presets: () => [],
    presetLoadError: "",
    canRun: false,
    presetWarnings: () => [],
    presetFullyInvalid: false,
    enablePresets: true,
    showLiveQuotes: false,
  },
)

defineEmits<{
  apply: [id: number]
  save: []
  remove: [id: number]
  dismiss: []
}>()

// Shared live-quote column choices (module singletons). Rendered inside the
// dialog only when `showLiveQuotes` is set (equities/futures, not sector).
const { showChange, showPrice } = useLiveQuoteToggle()

function frequencyOptions(screener: string): FrequencyOption[] {
  const supported = props.screeners.find((item) => item.name === screener)?.supported_frequencies
  if (!supported?.length) return props.frequencies
  const allowed = new Set(supported)
  return props.frequencies.filter((frequency) => allowed.has(frequency.value))
}
</script>

<template>
  <!-- Scope picker (market / group / category) is page-specific. -->
  <slot />

  <!-- Quick-select presets -->
  <ScreenPresetBar
    v-if="enablePresets"
    :presets="presets"
    :load-error="presetLoadError"
    :can-save="canRun"
    :warnings="presetWarnings"
    :fully-invalid="presetFullyInvalid"
    @apply="$emit('apply', $event)"
    @save="$emit('save')"
    @remove="$emit('remove', $event)"
    @dismiss="$emit('dismiss')"
  />

  <!-- Conditions: each indicator picks its own periods & ranges (AND) -->
  <div>
    <div class="flex items-center justify-between gap-2">
      <h3 class="text-sm font-semibold text-gray-700">筛选条件</h3>
      <button
        type="button"
        @click="addCondition"
        class="inline-flex items-center gap-1 rounded-md border border-blue-600 px-2.5 py-1 text-xs font-medium text-blue-600 transition hover:bg-blue-50"
      >
        + 指标
      </button>
    </div>

    <slot name="hint" />

    <div class="mt-3 space-y-3">
      <div v-for="(cond, ci) in conditions" :key="cond.id">
        <!-- Indicator picker + remove -->
        <div class="flex items-center gap-2 px-1 py-1.5">
          <span class="text-xs tabular-nums text-gray-300">{{ ci + 1 }}</span>
          <select
            :value="cond.screener"
            :title="screeners.find((s) => s.name === cond.screener)?.description || undefined"
            @change="changeScreener(cond, ($event.target as HTMLSelectElement).value)"
            class="flex-1 rounded-md border border-gray-300 px-2 py-1.5 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
          >
            <option v-for="s in screeners" :key="s.name" :value="s.name">
              {{ s.label }}
            </option>
          </select>
          <button
            type="button"
            @click="removeCondition(cond.id)"
            class="rounded-md p-1 text-gray-400 transition hover:bg-gray-200 hover:text-gray-600 disabled:cursor-not-allowed disabled:opacity-40"
            title="删除指标"
          >
            <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
            </svg>
          </button>
        </div>

        <!-- Period rows, each with its own range -->
        <div class="space-y-1.5 pl-5">
          <div
            v-for="p in cond.periods"
            :key="p.id"
            class="flex flex-wrap items-center gap-x-3 gap-y-2 px-1 py-1.5 sm:flex-nowrap"
          >
            <select
              v-if="!isMultiFreq(cond.screener)"
              v-model="p.freq"
              class="shrink-0 rounded-md border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
            >
              <option v-for="f in frequencyOptions(cond.screener)" :key="f.value" :value="f.value">
                {{ f.label }}
              </option>
            </select>
            <span
              v-else
              class="shrink-0 rounded-md bg-gray-100 px-2 py-1 text-sm text-gray-500"
              title="该指标使用固定的多周期组合，无需选择周期"
              >{{ multiFreqLabel(cond.screener) }}</span
            >

            <template v-for="param in screenerParams(cond.screener)" :key="param.name">
              <label class="flex shrink-0 items-center gap-1 text-xs text-gray-600" :title="param.help || undefined">
                <span class="whitespace-nowrap">{{ param.label }}</span>
                <select
                  v-if="param.type === 'enum'"
                  v-model="p.params[param.name]"
                  class="rounded-md border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
                >
                  <option v-for="opt in param.options || []" :key="String(opt.value)" :value="opt.value">
                    {{ opt.label }}
                  </option>
                </select>
                <input
                  v-else
                  v-model.number="p.params[param.name]"
                  type="number"
                  :placeholder="param.placeholder || (param.default != null ? String(param.default) : '不限')"
                  :min="param.min ?? undefined"
                  :max="param.max ?? undefined"
                  :step="param.type === 'float' ? 'any' : 1"
                  class="w-20 rounded-md border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
                />
              </label>
            </template>

            <button
              type="button"
              @click="removePeriod(cond, p.id)"
              :disabled="cond.periods.length === 1"
              class="ml-auto rounded-md p-1 text-gray-400 transition hover:bg-gray-200 hover:text-gray-600 disabled:cursor-not-allowed disabled:opacity-40"
              title="删除周期"
            >
              <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
                <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
              </svg>
            </button>
          </div>

          <button
            type="button"
            @click="addPeriod(cond)"
            class="text-xs font-medium text-blue-600 transition hover:text-blue-700"
          >
            + 周期
          </button>
        </div>
      </div>
    </div>
  </div>

  <!-- Shared display options: which quote columns the results table shows. One
       request carries both fields, so these only control rendering. -->
  <div v-if="showLiveQuotes" class="mt-4 border-t border-gray-100 pt-3">
    <p class="mb-2 text-xs text-gray-400">在结果中显示</p>
    <div class="flex items-center gap-5">
      <label class="flex cursor-pointer items-center gap-2 text-sm text-gray-700">
        <input v-model="showChange" type="checkbox" class="cursor-pointer" />
        涨跌幅
      </label>
      <label class="flex cursor-pointer items-center gap-2 text-sm text-gray-700">
        <input v-model="showPrice" type="checkbox" class="cursor-pointer" />
        价格
      </label>
    </div>
  </div>
</template>
