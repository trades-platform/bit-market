<script setup lang="ts">
import { computed } from "vue"
import type { StrategyCodeRow, StrategyPreset, StrategyRunResult } from "../../api/strategies"
import { fmtMoney, fmtPct, fmtShares, fmtWeight } from "../../utils/strategyFormat"
import StrategyDayTable, { type DayCash, type DayRow } from "./StrategyDayTable.vue"
import StrategyOrderTable from "./StrategyOrderTable.vue"

// The stored detail of one run — what was signalled at run time, which can differ from a later
// replay of that day (cutoff runs): target book, actual positions, orders, and every code's raw
// scores, verdicts, flags, weights and shares. Rendered from the run alone, never from the replay.
const props = defineProps<{ result: StrategyRunResult; presets?: StrategyPreset[] }>()

const ROLE_LABELS: Record<string, string> = { primary: "主评分", secondary: "过滤评分", efficiency: "效率分量" }

const codes = computed<StrategyCodeRow[]>(() => props.result.codes ?? [])
const targetMembers = computed(() => props.result.target?.members ?? [])
const positions = computed(() => props.result.positions ?? [])
/** The roles this run scored with: recorded on the run since blend presets (more than two roles);
 * older runs only had primary/secondary (a single-role preset records no secondary). */
const roles = computed<string[]>(() =>
  props.result.roles?.length
    ? props.result.roles
    : codes.value.some((c) => c.secondary_gate !== null && c.secondary_gate !== undefined)
      ? ["primary", "secondary"]
      : ["primary"],
)
const roleLabels = computed(() => roles.value.map((r) => props.result.role_labels?.[r] ?? ROLE_LABELS[r] ?? r))
/** Roles with neither bound in the preset the run used (its gate always passes). */
const rankOnly = computed(() => {
  const preset = props.presets?.find((p) => p.key === props.result.config?.preset)
  return roles.value.map((r) => {
    const role = preset?.roles.find((p) => p.name === r)
    return !!role && role.minimum === null && role.maximum === null
  })
})
/** `<role>_raw` / `<role>_gate` of one row (every role's, not just primary/secondary). */
function roleValue<T>(c: StrategyCodeRow, key: string): T | null {
  return ((c as unknown as Record<string, unknown>)[key] as T | undefined) ?? null
}
const dayRows = computed<DayRow[]>(() =>
  codes.value.map((c) => ({
    code: c.code,
    name: c.name,
    type: c.type,
    raw: roles.value.map((r) => roleValue<number>(c, `${r}_raw`)),
    verdicts: roles.value.map((r) => roleValue<string>(c, `${r}_gate`)),
    score: c.score,
    rank: c.rank,
    target: c.target ?? (c.target_weight_pct ?? 0) > 0,
    protected: c.protected,
    held: c.held,
    targetWeight: c.target_weight_pct === null ? null : c.target_weight_pct / 100,
    actualWeight: c.actual_weight_pct === null ? null : c.actual_weight_pct / 100,
    shares: c.shares,
  })),
)
const cash = computed<DayCash>(() => {
  const value = props.result.portfolio_value ?? 0
  const amount = props.result.cash ?? 0
  return {
    targetWeight: props.result.target?.cash_weight ?? 0,
    actualWeight: value > 0 ? amount / value : 0,
    amount,
  }
})
</script>

<template>
  <div class="space-y-2 text-xs">
    <p v-if="result.headline" class="font-medium text-gray-800">{{ result.headline }}</p>
    <p v-if="result.reason" class="text-gray-600">{{ result.reason }}</p>
    <template v-if="codes.length">
      <div class="grid grid-cols-1 gap-3 lg:grid-cols-2">
        <div>
          <p class="font-medium text-gray-600">目标</p>
          <p>
            {{ targetMembers.length ? targetMembers.join("、") : "目标空仓" }}
            · 目标现金 {{ fmtWeight(result.target?.cash_weight ?? 0) }}
          </p>
        </div>
        <div>
          <p class="font-medium text-gray-600">实际持仓</p>
          <p v-for="p in positions" :key="p.code">
            {{ p.code }} {{ p.name }} {{ fmtShares(p.shares) }} 股 · {{ fmtMoney(p.value) }} · {{ fmtPct(p.actual_weight_pct) }}
          </p>
          <p>现金 {{ fmtMoney(result.cash) }}</p>
        </div>
      </div>
      <div>
        <p class="font-medium text-gray-600">订单</p>
        <StrategyOrderTable :rows="codes" />
      </div>
      <StrategyDayTable
        :date="result.as_of ?? ''"
        :rows="dayRows"
        :cash="cash"
        :role-labels="roleLabels"
        :rank-only="rankOnly"
        :synthesized="!!result.today"
      />
    </template>
    <ul v-if="result.notes?.length" class="list-disc pl-4 text-gray-500">
      <li v-for="n in result.notes" :key="n">{{ n }}</li>
    </ul>
  </div>
</template>
