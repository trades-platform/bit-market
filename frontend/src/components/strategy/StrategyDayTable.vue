<script setup lang="ts">
import { fmtMoney, fmtNum, fmtShares, fmtWeight, VERDICT_LABELS } from "../../utils/strategyFormat"

export interface DayRow {
  code: string
  name: string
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
defineProps<{
  date: string
  rows: DayRow[]
  cash: DayCash
  roleLabels: string[]
  /** Omitted where the preset is not at hand (stored runs). */
  topK?: number | null
  synthesized: boolean
}>()

function verdictText(v: string | null): string {
  return v === null ? "—" : VERDICT_LABELS[v] ?? v
}
</script>

<template>
  <div class="overflow-x-auto">
    <p class="mb-1 text-xs text-gray-500">
      {{ date }} 各标的状态<template v-if="topK">（持仓 {{ topK }} 只）</template>
      <span v-if="synthesized" class="ml-1 rounded bg-purple-100 px-1 text-purple-700">盘中合成</span>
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
          <td class="px-2 py-1"><span class="font-mono">{{ r.code }}</span> {{ r.name }}</td>
          <td v-for="(value, i) in r.raw" :key="`raw-${i}`" class="px-2 py-1">{{ fmtNum(value) }}</td>
          <td
            v-for="(verdict, i) in r.verdicts"
            :key="`gate-${i}`"
            class="px-2 py-1"
            :class="verdict === 'pass' ? 'text-gray-700' : 'text-gray-400'"
          >
            {{ verdictText(verdict) }}
          </td>
          <td class="px-2 py-1">{{ fmtNum(r.score) }}</td>
          <td class="px-2 py-1">{{ r.rank ?? "—" }}</td>
          <td class="px-2 py-1">{{ r.target ? "✓" : "" }}</td>
          <td class="px-2 py-1">{{ r.protected ? "✓" : "" }}</td>
          <td class="px-2 py-1">{{ r.held ? "✓" : "" }}</td>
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
