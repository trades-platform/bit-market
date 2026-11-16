<script setup lang="ts">
import { computed } from "vue"
import type { ReplayView } from "../../api/strategies"
import {
  TRADING_DAYS_PER_YEAR,
  currentDrawdown,
  maxDrawdown,
  navPoints,
  periodReturns,
  returnSummary,
} from "../../utils/navStats"
import { fmtNum, fmtWeight } from "../../utils/strategyFormat"
import StrategyNavChart from "./StrategyNavChart.vue"
import StrategyReturnCalendar, { type CalendarTab } from "./StrategyReturnCalendar.vue"

// The 净值曲线 tab: on the left the window's drawdown, the NAV chart and the return summary; on the
// right the return calendar (stacked on narrow screens). Everything is measured within the loaded
// window. `base` is the NAV before the window's first day when known (1.0 when the window starts at
// the strategy's first day), else null.
const props = defineProps<{ replay: ReplayView; base: number | null; windowLabel: string }>()
const calendarTab = defineModel<CalendarTab>("calendarTab", { required: true })
const calendarMonth = defineModel<string | null>("calendarMonth", { required: true })

const points = computed(() => navPoints(props.replay.dates, props.replay.nav))
// The initial capital is the first peak when the window starts at the strategy's first day, so a
// first-day loss is a drawdown here as it is in the period returns.
const drawdown = computed(() => maxDrawdown(points.value, props.base))
const current = computed(() => currentDrawdown(points.value, props.base))
const tradeDates = computed(() => props.replay.trades.map((t) => t.date))
const dayPeriods = computed(() => periodReturns(points.value, "day", props.base, tradeDates.value))
const monthPeriods = computed(() => periodReturns(points.value, "month", props.base, tradeDates.value))
const yearPeriods = computed(() => periodReturns(points.value, "year", props.base, tradeDates.value))
/** Win rate and best/worst count the periods of the calendar tab shown: days, months or years. */
const unit = computed(() => ({ daily: "日", monthly: "月", yearly: "年" })[calendarTab.value])
const summary = computed(() =>
  returnSummary(
    points.value,
    { daily: dayPeriods.value, monthly: monthPeriods.value, yearly: yearPeriods.value }[calendarTab.value],
    props.base,
  ),
)
const baseNote = computed(() =>
  props.base !== null
    ? "收益、年化与回撤以初始资金（净值 1.0）为基准"
    : "窗口截断：收益、年化与回撤以窗口首日净值为基准",
)

function loss(depth: number): string {
  return depth > 0 ? `-${fmtWeight(depth)}` : "0.00%"
}

function signed(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—"
  return `${value > 0 ? "+" : ""}${fmtWeight(value)}`
}

function tone(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value) || value === 0) return "text-gray-800"
  return value > 0 ? "text-red-600" : "text-green-600"
}
</script>

<template>
  <div class="grid grid-cols-1 items-start gap-4 xl:grid-cols-[minmax(0,5fr)_minmax(0,3fr)]">
    <div class="min-w-0 space-y-3">
      <div class="flex flex-wrap items-baseline gap-x-5 gap-y-1 rounded bg-gray-50 px-3 py-2 text-sm">
        <span class="text-xs text-gray-500">最大回撤（窗口内 · {{ windowLabel }}）</span>
        <template v-if="drawdown && drawdown.depth > 0">
          <span class="font-medium text-green-600">{{ loss(drawdown.depth) }}</span>
          <span class="text-xs text-gray-600">
            峰值 {{ drawdown.peak.date ?? "初始资金" }}（{{ fmtNum(drawdown.peak.nav) }}） → 谷底 {{ drawdown.trough.date }}（{{ fmtNum(drawdown.trough.nav) }}）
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
          <template v-if="current.depth > 0">（距峰值 {{ current.peak.date ?? "初始资金" }}）</template>
        </span>
      </div>

      <StrategyNavChart
        :dates="replay.dates"
        :nav="replay.nav"
        :trades="replay.trades"
        :drawdown="drawdown"
        :replay="replay"
        :base="base"
      />
      <p v-if="replay.synthesized_last_day" class="text-xs text-purple-700">
        末日 {{ replay.as_of }} 为盘中合成（截至 {{ replay.cutoff }}）的已入账净值，已计入回撤与收益统计。
      </p>

      <section v-if="summary" class="space-y-1 rounded border border-gray-200 px-3 py-2" aria-label="区间汇总">
        <dl class="flex flex-wrap gap-x-5 gap-y-1 text-sm text-gray-500">
          <div class="flex gap-1"><dt>区间总收益</dt><dd class="font-bold tabular-nums" :class="tone(summary.totalReturn)">{{ signed(summary.totalReturn) }}</dd></div>
          <div class="flex gap-1">
            <dt>年化（{{ summary.bars }} 个交易日）</dt>
            <dd class="font-bold tabular-nums" :class="tone(summary.annualized)">{{ signed(summary.annualized) }}</dd>
          </div>
          <div class="flex gap-1">
            <dt>胜率（盈利{{ unit }}占比）</dt>
            <dd class="font-bold tabular-nums text-gray-800">
              {{ summary.winRate === null ? "—" : fmtWeight(summary.winRate, 1) }}
              <span class="text-xs font-normal text-gray-400">{{ summary.wins }}/{{ summary.periods }}</span>
            </dd>
          </div>
          <div class="flex gap-1">
            <dt>最好{{ unit }}</dt>
            <dd class="font-bold tabular-nums" :class="tone(summary.best?.return)">
              {{ signed(summary.best?.return) }}
              <span v-if="summary.best" class="text-xs font-normal text-gray-400">{{ summary.best.period }}</span>
            </dd>
          </div>
          <div class="flex gap-1">
            <dt>最差{{ unit }}</dt>
            <dd class="font-bold tabular-nums" :class="tone(summary.worst?.return)">
              {{ signed(summary.worst?.return) }}
              <span v-if="summary.worst" class="text-xs font-normal text-gray-400">{{ summary.worst.period }}</span>
            </dd>
          </div>
        </dl>
        <p class="text-xs text-gray-400">
          窗口内 · {{ baseNote }}；年化 = (1 + 区间收益)^({{ TRADING_DAYS_PER_YEAR }} / 收益日数) − 1，按 {{ TRADING_DAYS_PER_YEAR }} 个交易日/年
        </p>
      </section>
    </div>

    <StrategyReturnCalendar
      v-model:tab="calendarTab"
      v-model:month="calendarMonth"
      :months="monthPeriods"
      :years="yearPeriods"
      :days="dayPeriods"
      :total="summary?.totalReturn ?? null"
    />
  </div>
</template>
