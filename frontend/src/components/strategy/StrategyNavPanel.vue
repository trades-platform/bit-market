<script setup lang="ts">
import { computed } from "vue"
import type { ReplayView } from "../../api/strategies"
import {
  type Granularity,
  currentDrawdown,
  maxDrawdown,
  navPoints,
  periodReturns,
  returnSummary,
} from "../../utils/navStats"
import { fmtNum, fmtWeight } from "../../utils/strategyFormat"
import StrategyNavChart from "./StrategyNavChart.vue"
import StrategyReturnTable from "./StrategyReturnTable.vue"

// The 净值曲线 tab: the window's maximum/current drawdown above the NAV chart, then per-period returns.
// Everything is measured within the loaded window. `base` is the NAV before the window's first day
// when known (1.0 when the window starts at the strategy's first day), else null.
const props = defineProps<{ replay: ReplayView; base: number | null; windowLabel: string }>()
const granularity = defineModel<Granularity>("granularity", { required: true })

const points = computed(() => navPoints(props.replay.dates, props.replay.nav))
const drawdown = computed(() => maxDrawdown(points.value))
const current = computed(() => currentDrawdown(points.value))
const tradeDates = computed(() => props.replay.trades.map((t) => t.date))
const periods = computed(() => periodReturns(points.value, granularity.value, props.base, tradeDates.value))
const summary = computed(() => returnSummary(points.value, periods.value, props.base))
const baseNote = computed(() =>
  props.base !== null ? "首期以初始资金（净值 1.0）为基准" : "窗口截断：首期以窗口首日净值为基准",
)

function loss(depth: number): string {
  return depth > 0 ? `-${fmtWeight(depth)}` : "0.00%"
}
</script>

<template>
  <div class="space-y-4">
    <div class="flex flex-wrap items-baseline gap-x-5 gap-y-1 rounded bg-gray-50 px-3 py-2 text-sm">
      <span class="text-xs text-gray-500">最大回撤（窗口内 · {{ windowLabel }}）</span>
      <template v-if="drawdown && drawdown.depth > 0">
        <span class="font-medium text-green-600">{{ loss(drawdown.depth) }}</span>
        <span class="text-xs text-gray-600">
          峰值 {{ drawdown.peak.date }}（{{ fmtNum(drawdown.peak.nav) }}） → 谷底 {{ drawdown.trough.date }}（{{ fmtNum(drawdown.trough.nav) }}）
        </span>
        <span class="text-xs text-gray-600">
          <template v-if="drawdown.recovery">恢复 {{ drawdown.recovery.date }}</template>
          <span v-else class="text-amber-700">未恢复</span>
        </span>
        <span class="text-xs text-gray-600" title="下跌：峰值→谷底；持续：峰值→恢复（未恢复则至窗口末）；均按交易日计">
          下跌 {{ drawdown.declineBars }} 个交易日 · 持续 {{ drawdown.durationBars }} 个交易日{{ drawdown.recovery ? "" : "（至今）" }}
        </span>
      </template>
      <span v-else-if="drawdown" class="text-xs text-gray-600">窗口内无回撤</span>
      <span v-if="current" class="text-xs text-gray-600">
        当前回撤
        <span :class="current.depth > 0 ? 'font-medium text-green-600' : ''">{{ loss(current.depth) }}</span>
        <template v-if="current.depth > 0">（距峰值 {{ current.peak.date }}）</template>
      </span>
    </div>

    <StrategyNavChart :dates="replay.dates" :nav="replay.nav" :trades="replay.trades" :drawdown="drawdown" />
    <p v-if="replay.synthesized_last_day" class="text-xs text-purple-700">
      末日 {{ replay.as_of }} 为盘中合成（截至 {{ replay.cutoff }}）的已入账净值，已计入回撤与收益统计。
    </p>

    <StrategyReturnTable v-model:granularity="granularity" :periods="periods" :summary="summary" :base-note="baseNote" />
  </div>
</template>
