<script setup lang="ts">
import { computed } from "vue"
import { type PeriodStat, weekdayGrid } from "../../utils/navStats"
import { fmtWeight } from "../../utils/strategyFormat"

// The window's return calendar (after quant-live's 收益日历): 日收益 (one month's trading days,
// Monday–Friday), 月收益 (a year's twelve months, 3 × 4) and 年收益 (the window's years, 3 a row). A month
// drills down to its days, a year to its months; ‹ › page by month or by year with the tab, within
// the window. The tab and the month are models owned by the page, so tab switches keep them.
export type CalendarTab = "daily" | "monthly" | "yearly"

const props = defineProps<{
  months: PeriodStat[]
  years: PeriodStat[]
  days: PeriodStat[]
  /** The window's total return (the 累计收益 footer). */
  total: number | null
}>()
const tab = defineModel<CalendarTab>("tab", { required: true })
const month = defineModel<string | null>("month", { required: true })

const TABS: { value: CalendarTab; label: string }[] = [
  { value: "daily", label: "日收益" },
  { value: "monthly", label: "月收益" },
  { value: "yearly", label: "年收益" },
]
const WEEKDAYS = ["周一", "周二", "周三", "周四", "周五"]

const dayMonths = computed(() => [...new Set(props.days.map((d) => d.period.slice(0, 7)))])
const firstMonth = computed(() => dayMonths.value[0] ?? null)
const lastMonth = computed(() => dayMonths.value[dayMonths.value.length - 1] ?? null)
/** The shown month: the chosen one while it lies within the window's months, else the latest. */
const current = computed(() => {
  const m = month.value
  return m && firstMonth.value && lastMonth.value && m >= firstMonth.value && m <= lastMonth.value ? m : lastMonth.value
})
const currentYear = computed(() => current.value?.slice(0, 4) ?? "")

const monthByPeriod = computed(() => new Map(props.months.map((m) => [m.period, m])))
const yearByPeriod = computed(() => new Map(props.years.map((y) => [y.period, y])))
/**
 * The month's cells, Monday–Friday. Weekend days are simply absent (A-shares never trade then), so a
 * month starting on a Saturday or Sunday starts its first row on Monday: nothing shifts a column.
 */
const dayCells = computed(() => (current.value ? weekdayGrid(current.value, props.days).flat() : []))
const monthCells = computed(() =>
  Array.from({ length: 12 }, (_, i) => {
    const period = `${currentYear.value}-${String(i + 1).padStart(2, "0")}`
    return { label: `${i + 1}月`, period, stat: monthByPeriod.value.get(period) ?? null }
  }),
)
const yearRows = computed(() => [...props.years].reverse())

const periodLabel = computed(() => {
  if (!current.value) return "—"
  return tab.value === "daily" ? `${currentYear.value} 年 ${Number(current.value.slice(5, 7))} 月` : `${currentYear.value} 年`
})

function shiftMonth(value: string, delta: number): string {
  const total = Number(value.slice(0, 4)) * 12 + Number(value.slice(5, 7)) - 1 + delta
  return `${Math.floor(total / 12)}-${String((total % 12) + 1).padStart(2, "0")}`
}

/** The latest month with days in `year`, else that year's first. */
function monthOfYear(year: string): string {
  return dayMonths.value.filter((m) => m.startsWith(year)).pop() ?? `${year}-01`
}

const canPrev = computed(() =>
  !!current.value && !!firstMonth.value &&
  (tab.value === "daily" ? current.value > firstMonth.value : currentYear.value > firstMonth.value.slice(0, 4)),
)
const canNext = computed(() =>
  !!current.value && !!lastMonth.value &&
  (tab.value === "daily" ? current.value < lastMonth.value : currentYear.value < lastMonth.value.slice(0, 4)),
)

function step(delta: number): void {
  if (!current.value) return
  if (tab.value === "daily") month.value = shiftMonth(current.value, delta)
  else month.value = monthOfYear(String(Number(currentYear.value) + delta))
}

function openMonth(period: string): void {
  month.value = period
  tab.value = "daily"
}

function openYear(year: string): void {
  month.value = monthOfYear(year)
  tab.value = "monthly"
}

function signed(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—"
  return `${value > 0 ? "+" : ""}${fmtWeight(value)}`
}

function tone(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value) || value === 0) return "text-gray-700"
  return value > 0 ? "text-red-600" : "text-green-600"
}

// Shade by |return|: within ±0.05% is flat, then three tints and, beyond the last step, a solid
// fill with white text. Gains red, losses green, the project's colours; class names are spelled out
// so Tailwind keeps them. Days and months use quant-live's calLevel steps (3% / 8% / 15%). A year's
// return is far wider - most years here move well past 15%, which left nearly every year cell solid
// red - so years get their own steps (10% / 30% / 60%) on the same classes.
const UP = ["", "bg-red-600/[10%] text-red-600", "bg-red-600/[22%] text-red-600", "bg-red-600/[38%] text-red-700", "bg-red-600 text-white"]
const DOWN = ["", "bg-green-600/[10%] text-green-600", "bg-green-600/[22%] text-green-600", "bg-green-600/[38%] text-green-800", "bg-green-600 text-white"]
const FLAT = "bg-gray-100 text-gray-500"
const OFF = "bg-gray-50 text-gray-300"
const FLAT_BELOW = 0.0005
/** Upper bounds of tints 1–3; at or beyond the last is the solid fill. */
const DAY_MONTH_STEPS = [0.03, 0.08, 0.15]
const YEAR_STEPS = [0.1, 0.3, 0.6]

function level(value: number, steps: readonly number[]): number {
  const a = Math.abs(value)
  if (a < FLAT_BELOW) return 0
  const i = steps.findIndex((bound) => a < bound)
  return i < 0 ? steps.length + 1 : i + 1
}

function shade(stat: PeriodStat | null | undefined, steps: readonly number[] = DAY_MONTH_STEPS): string {
  if (!stat) return OFF
  const lv = level(stat.return, steps)
  return lv === 0 ? FLAT : stat.return > 0 ? UP[lv] : DOWN[lv]
}
</script>

<template>
  <section class="min-w-0 rounded-lg border border-gray-200 p-3" aria-label="收益日历">
    <div class="flex gap-1" role="tablist" aria-label="收益维度切换">
      <button
        v-for="t in TABS"
        :key="t.value"
        type="button"
        role="tab"
        :aria-selected="tab === t.value"
        class="flex-1 rounded border py-1.5 text-xs"
        :class="tab === t.value ? 'border-blue-300 bg-blue-50 font-semibold text-blue-700' : 'border-gray-200 bg-gray-50 text-gray-500 hover:text-gray-800'"
        @click="tab = t.value"
      >
        {{ t.label }}
      </button>
    </div>

    <p v-if="!current" class="py-6 text-center text-sm text-gray-500">窗口内不足以计算收益。</p>
    <template v-else>
      <div v-if="tab !== 'yearly'" class="my-3 flex items-center justify-center gap-2">
        <button
          type="button"
          class="h-7 w-7 rounded border border-gray-200 bg-gray-50 text-gray-500 hover:text-gray-800 disabled:opacity-40"
          aria-label="上一期"
          :disabled="!canPrev"
          @click="step(-1)"
        >
          ‹
        </button>
        <span class="min-w-24 text-center text-sm font-bold tabular-nums text-gray-800" data-cal-period>{{ periodLabel }}</span>
        <button
          type="button"
          class="h-7 w-7 rounded border border-gray-200 bg-gray-50 text-gray-500 hover:text-gray-800 disabled:opacity-40"
          aria-label="下一期"
          :disabled="!canNext"
          @click="step(1)"
        >
          ›
        </button>
      </div>

      <div v-if="tab === 'daily'" data-cal="daily">
        <div class="mb-1 grid grid-cols-5 gap-1 text-center text-xs text-gray-500" aria-hidden="true">
          <span v-for="w in WEEKDAYS" :key="w">{{ w }}</span>
        </div>
        <div class="grid grid-cols-5 gap-1">
          <template v-for="(cell, i) in dayCells" :key="i">
            <span v-if="!cell" />
            <div
              v-else
              class="min-h-16 rounded px-1 py-1.5 text-center"
              :class="shade(cell.stat)"
              :title="cell.stat ? `${cell.date}：${signed(cell.stat.return)}` : `${cell.date}：无交易数据`"
            >
              <div class="text-xs" :class="cell.stat ? 'font-semibold' : ''">{{ cell.day }}</div>
              <div v-if="cell.stat" class="mt-0.5 text-[13px] font-bold tabular-nums">{{ signed(cell.stat.return) }}</div>
            </div>
          </template>
        </div>
        <p class="mt-3 text-center text-sm text-gray-500" data-cal-foot>
          当月收益 <b :class="tone(monthByPeriod.get(current)?.return)">{{ signed(monthByPeriod.get(current)?.return) }}</b>
        </p>
      </div>

      <div v-else-if="tab === 'monthly'" data-cal="monthly">
        <div class="grid grid-cols-3 gap-1">
          <template v-for="m in monthCells" :key="m.period">
            <div
              v-if="m.stat"
              role="button"
              tabindex="0"
              class="min-h-14 cursor-pointer rounded px-1 py-1.5 text-center hover:ring-1 hover:ring-gray-300 focus-visible:ring-1 focus-visible:ring-blue-500 focus-visible:outline-none"
              :class="shade(m.stat)"
              :title="`查看 ${m.label} 逐日收益`"
              @click="openMonth(m.period)"
              @keydown.enter.space.prevent="openMonth(m.period)"
            >
              <div class="text-xs font-semibold">{{ m.label }}</div>
              <div class="mt-0.5 text-[13px] font-bold tabular-nums">{{ signed(m.stat.return) }}</div>
            </div>
            <div v-else class="min-h-14 rounded px-1 py-1.5 text-center" :class="OFF">
              <div class="text-xs">{{ m.label }}</div>
            </div>
          </template>
        </div>
        <p class="mt-3 text-center text-sm text-gray-500" data-cal-foot>
          {{ currentYear }} 年收益 <b :class="tone(yearByPeriod.get(currentYear)?.return)">{{ signed(yearByPeriod.get(currentYear)?.return) }}</b>
        </p>
      </div>

      <div v-else data-cal="yearly" class="mt-3">
        <!-- Only years with data, newest top-left, filled row by row; a short last row stays left. -->
        <div class="grid grid-cols-3 gap-1">
          <div
            v-for="y in yearRows"
            :key="y.period"
            role="button"
            tabindex="0"
            class="min-h-14 cursor-pointer rounded px-1 py-1.5 text-center hover:ring-1 hover:ring-gray-300 focus-visible:ring-1 focus-visible:ring-blue-500 focus-visible:outline-none"
            :class="shade(y, YEAR_STEPS)"
            :title="`查看 ${y.period} 年月收益`"
            @click="openYear(y.period)"
            @keydown.enter.space.prevent="openYear(y.period)"
          >
            <div class="text-xs font-semibold">{{ y.period }}</div>
            <div class="mt-0.5 text-[13px] font-bold tabular-nums">{{ signed(y.return) }}</div>
          </div>
        </div>
        <p class="mt-3 text-center text-sm text-gray-500" data-cal-foot>
          累计收益 <b :class="tone(total)">{{ signed(total) }}</b>
        </p>
      </div>
    </template>
  </section>
</template>
