<script setup lang="ts">
import { computed } from "vue"
import type { ReplayView, StrategyPreset } from "../../api/strategies"
import StrategyDayTable, { type DayCash, type DayRow } from "./StrategyDayTable.vue"
import StrategyScoreChart from "./StrategyScoreChart.vue"

// The 每日评分 tab: score chart and the selected day's table. The selection and the hidden codes are
// models owned by the page, so switching tabs (which unmounts the chart) keeps them.
const props = defineProps<{ replay: ReplayView; preset: StrategyPreset | null }>()
const selectedDate = defineModel<string | null>("selectedDate", { required: true })
const hidden = defineModel<Set<string>>("hidden", { required: true })

const rankOnly = computed(() =>
  props.replay.roles.map((r) => {
    const role = props.preset?.roles.find((p) => p.name === r)
    return !!role && role.minimum === null && role.maximum === null
  }),
)
const roleLabels = computed(() =>
  props.replay.roles.map((r) => props.preset?.roles.find((p) => p.name === r)?.label ?? r),
)
/** The selected day's index (latest by default, and when the selection left the window). */
const dayIndex = computed(() => {
  const view = props.replay
  if (view.dates.length === 0) return -1
  const i = selectedDate.value ? view.dates.indexOf(selectedDate.value) : -1
  return i >= 0 ? i : view.dates.length - 1
})
const dayDate = computed(() => (dayIndex.value >= 0 ? props.replay.dates[dayIndex.value] : ""))
const dayRows = computed<DayRow[]>(() => {
  const view = props.replay
  const i = dayIndex.value
  if (i < 0) return []
  const members = new Map(view.members.map((m) => [m.code, m]))
  return view.codes.map((code) => {
    const s = view.series[code]
    const member = members.get(code)
    return {
      code,
      name: member?.name ?? "",
      type: member?.type,
      market: member?.market,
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
  const view = props.replay
  const i = dayIndex.value
  return {
    targetWeight: i >= 0 ? view.target_cash_weight[i] : 0,
    actualWeight: i >= 0 ? view.actual_cash_weight[i] : 0,
    amount: i >= 0 ? view.cash[i] : 0,
  }
})
const daySynthesized = computed(
  () => !!props.replay.synthesized_last_day && dayIndex.value === props.replay.dates.length - 1,
)
</script>

<template>
  <div class="space-y-3">
    <StrategyScoreChart
      v-model:hidden="hidden"
      :replay="replay"
      :preset="preset"
      :selected-date="dayDate"
      @select-date="selectedDate = $event"
    />
    <StrategyDayTable
      :date="dayDate"
      :rows="dayRows"
      :cash="dayCash"
      :role-labels="roleLabels"
      :top-k="preset?.top_k ?? 0"
      :rank-only="rankOnly"
      :synthesized="daySynthesized"
    />
  </div>
</template>
