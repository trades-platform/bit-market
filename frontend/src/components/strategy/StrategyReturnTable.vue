<script setup lang="ts">
import { computed } from "vue"
import { type Granularity, type PeriodStat, type ReturnSummary, TRADING_DAYS_PER_YEAR } from "../../utils/navStats"
import { fmtNum, fmtWeight } from "../../utils/strategyFormat"

// Per-period returns of the NAV window (newest first) under a summary; the period size is a model
// owned by the page so it survives tab switches. A-share colours: gains red, losses green.
const props = defineProps<{ periods: PeriodStat[]; summary: ReturnSummary | null; baseNote: string }>()
const granularity = defineModel<Granularity>("granularity", { required: true })

const GRANULARITIES: { value: Granularity; label: string }[] = [
  { value: "day", label: "日" },
  { value: "month", label: "月" },
  { value: "year", label: "年" },
]

const unit = computed(() => GRANULARITIES.find((g) => g.value === granularity.value)?.label ?? "")
const rows = computed(() => [...props.periods].reverse())

function signed(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—"
  return `${value > 0 ? "+" : ""}${fmtWeight(value)}`
}

function tone(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value) || value === 0) return "text-gray-700"
  return value > 0 ? "text-red-600" : "text-green-600"
}
</script>

<template>
  <section class="space-y-2">
    <div class="flex flex-wrap items-center gap-3">
      <h4 class="text-sm font-medium text-gray-700">收益统计（窗口内）</h4>
      <div class="flex overflow-hidden rounded border border-gray-300 text-xs" role="group" aria-label="统计粒度">
        <button
          v-for="g in GRANULARITIES"
          :key="g.value"
          type="button"
          class="px-3 py-1"
          :class="granularity === g.value ? 'bg-blue-600 text-white' : 'bg-white text-gray-700 hover:bg-gray-50'"
          :aria-pressed="granularity === g.value"
          @click="granularity = g.value"
        >
          {{ g.label }}
        </button>
      </div>
      <span class="text-xs text-gray-400">{{ baseNote }}；年化按 {{ TRADING_DAYS_PER_YEAR }} 个交易日/年复利折算</span>
    </div>

    <dl v-if="summary" class="grid grid-cols-2 gap-3 text-sm md:grid-cols-5">
      <div class="rounded border border-gray-200 px-3 py-2">
        <dt class="text-xs text-gray-500">区间总收益</dt>
        <dd class="font-medium" :class="tone(summary.totalReturn)">{{ signed(summary.totalReturn) }}</dd>
      </div>
      <div class="rounded border border-gray-200 px-3 py-2">
        <dt class="text-xs text-gray-500">年化收益（{{ summary.bars }} 个交易日）</dt>
        <dd class="font-medium" :class="tone(summary.annualized)">{{ signed(summary.annualized) }}</dd>
      </div>
      <div class="rounded border border-gray-200 px-3 py-2">
        <dt class="text-xs text-gray-500">胜率（盈利{{ unit }}占比）</dt>
        <dd class="font-medium">
          {{ summary.winRate === null ? "—" : fmtWeight(summary.winRate, 1) }}
          <span class="text-xs font-normal text-gray-400">{{ summary.wins }}/{{ summary.periods }}</span>
        </dd>
      </div>
      <div class="rounded border border-gray-200 px-3 py-2">
        <dt class="text-xs text-gray-500">最好{{ unit }}</dt>
        <dd class="font-medium" :class="tone(summary.best?.return)">
          {{ signed(summary.best?.return) }}
          <span v-if="summary.best" class="text-xs font-normal text-gray-400">{{ summary.best.period }}</span>
        </dd>
      </div>
      <div class="rounded border border-gray-200 px-3 py-2">
        <dt class="text-xs text-gray-500">最差{{ unit }}</dt>
        <dd class="font-medium" :class="tone(summary.worst?.return)">
          {{ signed(summary.worst?.return) }}
          <span v-if="summary.worst" class="text-xs font-normal text-gray-400">{{ summary.worst.period }}</span>
        </dd>
      </div>
    </dl>

    <div class="max-h-80 overflow-y-auto rounded border border-gray-200">
      <table class="min-w-full text-sm">
        <thead class="sticky top-0 bg-gray-50 text-left text-xs text-gray-500">
          <tr>
            <th class="px-3 py-1.5 font-medium">周期</th>
            <th class="px-3 py-1.5 text-right font-medium">期初净值</th>
            <th class="px-3 py-1.5 text-right font-medium">期末净值</th>
            <th class="px-3 py-1.5 text-right font-medium">收益率</th>
            <th v-if="granularity !== 'day'" class="px-3 py-1.5 text-right font-medium">期内最大回撤</th>
            <th class="px-3 py-1.5 text-right font-medium">成交笔数</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="p in rows" :key="p.period" class="border-t border-gray-100">
            <td class="px-3 py-1 font-mono text-gray-700">{{ p.period }}</td>
            <td class="px-3 py-1 text-right">{{ fmtNum(p.startNav) }}</td>
            <td class="px-3 py-1 text-right">{{ fmtNum(p.endNav) }}</td>
            <td class="px-3 py-1 text-right" :class="tone(p.return)">{{ signed(p.return) }}</td>
            <td v-if="granularity !== 'day'" class="px-3 py-1 text-right" :class="p.maxDrawdown > 0 ? 'text-green-600' : 'text-gray-500'">
              {{ p.maxDrawdown > 0 ? signed(-p.maxDrawdown) : "0.00%" }}
            </td>
            <td class="px-3 py-1 text-right text-gray-600">{{ p.trades }}</td>
          </tr>
          <tr v-if="rows.length === 0">
            <td colspan="6" class="px-3 py-3 text-sm text-gray-500">窗口内不足以计算收益。</td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>
