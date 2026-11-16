<script setup lang="ts">
import { computed } from "vue"
import { fmtMoney, fmtNum, fmtShares, fmtWeight, VERDICT_LABELS } from "../../utils/strategyFormat"
import CodeLink from "./CodeLink.vue"

export interface DayRow {
  code: string
  name: string
  type?: string
  market?: string | null
  raw: (number | null)[]
  verdicts: (string | null)[]
  score: number | null
  rank: number | null
  target: boolean
  protected: boolean
  held: boolean
  targetWeight: number | null
  actualWeight: number | null
  shares: number
}

export interface DayCash {
  targetWeight: number
  actualWeight: number
  amount: number
}

// Every code's state on one replayed day, plus cash.
const props = defineProps<{
  date: string
  rows: DayRow[]
  cash: DayCash
  roleLabels: string[]
  /** Omitted where the preset is not at hand (stored runs). */
  topK?: number | null
  /** Per role: it has neither a minimum nor a cap, so it only ranks and its gate always passes. */
  rankOnly?: boolean[]
  synthesized: boolean
}>()

function verdictText(v: string | null): string {
  return v === null ? "—" : VERDICT_LABELS[v] ?? v
}

// A-share colours: red = passed, green = failed.
const VERDICT_CLASSES: Record<string, string> = {
  pass: "font-semibold text-red-600",
  below_minimum: "text-green-600",
  above_maximum: "text-green-600",
}

function verdictClass(v: string | null): string {
  return (v && VERDICT_CLASSES[v]) || "text-gray-400"
}

/** Each role's best raw score of the day (bolded), over the codes that have one. */
const bestRaw = computed(() =>
  props.roleLabels.map((_, i) => {
    const values = props.rows.map((r) => r.raw[i]).filter((v): v is number => v !== null)
    return values.length ? Math.max(...values) : null
  }),
)
const bestScore = computed(() => {
  const values = props.rows.map((r) => r.score).filter((v): v is number => v !== null)
  return values.length ? Math.max(...values) : null
})

const RAW_VERDICT_COLOURS: Record<string, string> = {
  below_minimum: "text-green-600",
  above_maximum: "text-green-600",
  unavailable: "text-gray-400",
}

/** A raw score in green when it fails its gate, the day's best bold. */
function rawClass(r: DayRow, i: number): string {
  const value = r.raw[i]
  if (value === null) return "text-gray-400"
  const colour = RAW_VERDICT_COLOURS[r.verdicts[i] ?? ""] ?? ""
  return value === bestRaw.value[i] ? `${colour} font-bold` : colour
}

function scoreClass(r: DayRow): string {
  if (r.score === null) return "text-gray-400"
  if (r.score === bestScore.value) return "font-bold text-blue-700"
  return r.score < 0 ? "text-green-600" : ""
}

function rankClass(r: DayRow): string {
  if (r.rank === null) return "text-gray-400"
  return props.topK && r.rank <= props.topK ? "font-bold text-blue-700" : ""
}
</script>

<template>
  <div class="overflow-x-auto">
    <p class="mb-1 text-xs text-gray-500">
      {{ date }} 各标的状态<template v-if="topK">（持仓 {{ topK }} 只）</template>
      <span v-if="synthesized" class="ml-1 rounded bg-purple-100 px-1 text-purple-700">盘中合成</span>
      <span class="ml-2 text-gray-400">
        <b class="text-gray-600">粗体</b>=当日最高分 ·
        <b class="text-red-600">红</b>=门控通过 ·
        <span class="text-green-600">绿</span>=未通过（低于下限/高于上限）或负分<template v-if="topK"> ·
        <b class="text-blue-700">蓝</b>=进入持仓名次</template>
      </span>
    </p>
    <table class="min-w-full text-sm">
      <thead class="bg-gray-50 text-left text-xs text-gray-500">
        <tr>
          <th class="px-2 py-1">代码</th>
          <th v-for="label in roleLabels" :key="`raw-${label}`" class="px-2 py-1">{{ label }}</th>
          <th v-for="label in roleLabels" :key="`gate-${label}`" class="px-2 py-1">{{ label }}门控</th>
          <th class="px-2 py-1">门控后得分</th>
          <th class="px-2 py-1">排名</th>
          <th class="px-2 py-1">目标</th>
          <th class="px-2 py-1">锁定</th>
          <th class="px-2 py-1">持有</th>
          <th class="px-2 py-1">目标权重</th>
          <th class="px-2 py-1">实际权重</th>
          <th class="px-2 py-1">股数</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="r in rows" :key="r.code" class="border-t border-gray-100" :class="r.target ? 'bg-blue-50/50' : ''">
          <td class="px-2 py-1"><CodeLink :code="r.code" :name="r.name" :type="r.type" :market="r.market" /></td>
          <td
            v-for="(value, i) in r.raw"
            :key="`raw-${i}`"
            class="px-2 py-1"
            :class="rawClass(r, i)"
            :title="r.verdicts[i] && r.verdicts[i] !== 'pass' ? verdictText(r.verdicts[i]) : undefined"
          >
            {{ fmtNum(value) }}
          </td>
          <template v-for="(verdict, i) in r.verdicts" :key="`gate-${i}`">
            <td v-if="rankOnly?.[i] && verdict === 'pass'" class="px-2 py-1 text-gray-400" title="无上下限, 只参与排名">仅排名</td>
            <td v-else class="px-2 py-1" :class="verdictClass(verdict)">{{ verdictText(verdict) }}</td>
          </template>
          <td class="px-2 py-1" :class="scoreClass(r)">{{ fmtNum(r.score) }}</td>
          <td class="px-2 py-1" :class="rankClass(r)">{{ r.rank ?? "—" }}</td>
          <td class="px-2 py-1 font-bold text-blue-600">{{ r.target ? "✓" : "" }}</td>
          <td class="px-2 py-1 font-bold text-amber-600">{{ r.protected ? "✓" : "" }}</td>
          <td class="px-2 py-1 font-bold text-green-600">{{ r.held ? "✓" : "" }}</td>
          <td class="px-2 py-1">{{ fmtWeight(r.targetWeight) }}</td>
          <td class="px-2 py-1">{{ fmtWeight(r.actualWeight) }}</td>
          <td class="px-2 py-1">{{ fmtShares(r.shares) }}</td>
        </tr>
        <tr class="border-t border-gray-200 text-gray-600">
          <td class="px-2 py-1">现金</td>
          <td :colspan="roleLabels.length * 2 + 5" class="px-2 py-1 text-xs text-gray-400">{{ fmtMoney(cash.amount) }}</td>
          <td class="px-2 py-1">{{ fmtWeight(cash.targetWeight) }}</td>
          <td class="px-2 py-1">{{ fmtWeight(cash.actualWeight) }}</td>
          <td class="px-2 py-1" />
        </tr>
      </tbody>
    </table>
  </div>
</template>
