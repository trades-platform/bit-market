<script setup lang="ts">
import { computed, shallowRef, watch } from "vue"
import type { Strategy, StrategyMeta } from "../../api/strategies"
import { useStrategyReplay } from "../../composables/useStrategyReplay"
import { presetLabel, signalTimeLabel } from "../../utils/strategyFormat"
import StrategyDayTable, { type DayCash, type DayRow } from "./StrategyDayTable.vue"
import StrategyNavChart from "./StrategyNavChart.vue"
import StrategyPositions from "./StrategyPositions.vue"
import StrategyRunTable from "./StrategyRunTable.vue"
import StrategyScoreChart from "./StrategyScoreChart.vue"

// One strategy's detail: loads its replay and runs and owns the selected day.
const props = defineProps<{
  strategy: Strategy
  meta: StrategyMeta
  /** The run served by the operator's latest run-now request, highlighted in the history. */
  highlightRunId: number | null
  /** Bumped by the parent whenever a run finished, to reload replay and history. */
  refreshKey: number
}>()

const WINDOWS = [
  { value: null, label: "自起始日" },
  { value: 250, label: "近 250 日" },
  { value: 120, label: "近 120 日" },
  { value: 60, label: "近 60 日" },
]

const days = shallowRef<number | null>(null)
const selectedDate = shallowRef<string | null>(null)
const strategyId = computed(() => props.strategy.id)
const {
  replay,
  replayLoading,
  replayError,
  replayEmpty,
  runs,
  hasMoreRuns,
  runsLoading,
  runsError,
  details,
  detailErrors,
  refresh,
  loadMoreRuns,
  loadDetail,
} = useStrategyReplay(strategyId, days)

const preset = computed(() => props.meta.presets.find((p) => p.key === props.strategy.preset) ?? null)
const roleLabels = computed(() =>
  (replay.value?.roles ?? []).map((r) => preset.value?.roles.find((p) => p.name === r)?.label ?? r),
)
/** The selected day's index (latest by default, and when the selection left the window). */
const dayIndex = computed(() => {
  const view = replay.value
  if (!view || view.dates.length === 0) return -1
  const i = selectedDate.value ? view.dates.indexOf(selectedDate.value) : -1
  return i >= 0 ? i : view.dates.length - 1
})
const dayDate = computed(() => (dayIndex.value >= 0 ? replay.value!.dates[dayIndex.value] : ""))
const dayRows = computed<DayRow[]>(() => {
  const view = replay.value
  const i = dayIndex.value
  if (!view || i < 0) return []
  const names = new Map(view.members.map((m) => [m.code, m.name]))
  return view.codes.map((code) => {
    const s = view.series[code]
    return {
      code,
      name: names.get(code) ?? "",
      raw: view.roles.map((r) => (s[`${r}_raw`][i] as number | null) ?? null),
      verdicts: view.roles.map((r) => (s[`${r}_gate`][i] as string | null) ?? null),
      score: s.score[i],
      rank: s.rank[i],
      target: s.target[i],
      protected: s.protected[i],
      held: s.held[i],
      targetWeight: s.target_weight[i],
      actualWeight: s.actual_weight[i],
      shares: s.shares[i],
    }
  })
})
const dayCash = computed<DayCash>(() => {
  const view = replay.value
  const i = dayIndex.value
  return {
    targetWeight: view && i >= 0 ? view.target_cash_weight[i] : 0,
    actualWeight: view && i >= 0 ? view.actual_cash_weight[i] : 0,
    amount: view && i >= 0 ? view.cash[i] : 0,
  }
})
const daySynthesized = computed(
  () => !!replay.value?.synthesized_last_day && dayIndex.value === (replay.value?.dates.length ?? 0) - 1,
)
const groupWarning = computed(() => {
  const s = props.strategy
  if (s.pool_kind !== "group") return ""
  if (s.group_missing) return "分组已删除：请编辑策略，改选本人分组或改用列表。"
  if (!s.group_owned) return `分组「${s.group_name ?? s.group_id}」非本人分组：修改标的池需改选本人分组或改用列表。`
  return ""
})

watch(strategyId, () => (selectedDate.value = null))
watch([() => props.refreshKey, () => props.strategy.updated_at], () => void refresh())
</script>

<template>
  <section class="space-y-6 rounded-lg border border-gray-200 p-4">
    <header class="flex flex-wrap items-center gap-3">
      <h3 class="text-base font-medium text-gray-900">{{ strategy.name }}</h3>
      <span class="text-xs text-gray-500">
        {{ presetLabel(meta.presets, strategy.preset) }} · {{ signalTimeLabel(strategy.signal_time) }} · 起始 {{ strategy.start_date }}
      </span>
      <select v-model="days" class="ml-auto rounded border border-gray-300 px-2 py-1 text-xs">
        <option v-for="w in WINDOWS" :key="String(w.value)" :value="w.value">{{ w.label }}</option>
      </select>
      <button type="button" class="rounded border border-gray-300 px-2 py-1 text-xs text-gray-700" @click="refresh">刷新</button>
    </header>

    <p v-if="groupWarning" class="rounded bg-amber-50 px-3 py-2 text-sm text-amber-800">{{ groupWarning }}</p>
    <p v-if="replayError" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ replayError }}</p>
    <p v-else-if="replayLoading" class="text-sm text-gray-500">加载每日状态…</p>
    <p v-else-if="replayEmpty" class="rounded bg-blue-50 px-3 py-2 text-sm text-blue-800">
      尚无已保存的每日状态：首次运行会从起始日回放并保存每一天，之后每次运行只计算新的交易日。
      修改预设、标的池、费用、资金、起始日、成交价或信号时间会清空状态并在下次运行时重新回放。
    </p>

    <template v-if="replay">
      <StrategyPositions :view="replay" />
      <div>
        <h4 class="mb-1 text-sm font-medium text-gray-700">净值曲线</h4>
        <StrategyNavChart :dates="replay.dates" :nav="replay.nav" :trades="replay.trades" />
      </div>
      <div class="space-y-3">
        <h4 class="text-sm font-medium text-gray-700">每日评分</h4>
        <StrategyScoreChart :replay="replay" :preset="preset" :selected-date="dayDate" @select-date="selectedDate = $event" />
        <StrategyDayTable
          :date="dayDate"
          :rows="dayRows"
          :cash="dayCash"
          :role-labels="roleLabels"
          :top-k="preset?.top_k ?? 0"
          :synthesized="daySynthesized"
        />
      </div>
    </template>

    <div>
      <h4 class="mb-1 text-sm font-medium text-gray-700">运行记录</h4>
      <p v-if="runsError" class="mb-2 rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ runsError }}</p>
      <StrategyRunTable
        :runs="runs"
        :details="details"
        :detail-errors="detailErrors"
        :has-more="hasMoreRuns"
        :loading="runsLoading"
        :highlight-run-id="highlightRunId"
        @load-more="loadMoreRuns"
        @expand="loadDetail"
      />
    </div>
  </section>
</template>
