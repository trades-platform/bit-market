<script setup lang="ts">
import { computed } from "vue"
import type { ReplayView } from "../../api/strategies"
import CodeLink from "./CodeLink.vue"
import StrategyOrderTable from "./StrategyOrderTable.vue"
import { fmtMoney, fmtNum, fmtPct, fmtShares, fmtWeight, OUTCOME_LABELS } from "../../utils/strategyFormat"

// The paper portfolio of the latest replayed day: summary, target book vs actual positions
// (kept apart so 目标空仓 never reads as an empty holding), and the latest decision's orders.
const props = defineProps<{ view: ReplayView }>()

const last = computed(() => props.view.dates.length - 1)
const summary = computed(() => props.view.summary)
const rows = computed(() => summary.value.rows)
const targets = computed(() => rows.value.filter((r) => (r.target_weight_pct ?? 0) > 0))
const positions = computed(() => rows.value.filter((r) => r.shares > 0))
const orders = computed(() => rows.value.filter((r) => r.order_status !== null))
const targetCash = computed(() => props.view.target_cash_weight[last.value] ?? 0)
const actualCash = computed(() => props.view.actual_cash_weight[last.value] ?? 0)
const returnSinceStart = computed(() => summary.value.nav - 1)
const estimated = computed(() => orders.value.some((r) => r.order_estimated))
const markets = computed(() => new Map(props.view.members.map((m) => [m.code, m.market])))

function marketOf(code: string): string | null {
  return markets.value.get(code) ?? null
}

</script>

<template>
  <section class="space-y-4">
    <p class="rounded bg-gray-50 px-3 py-2 text-sm font-medium text-gray-800">{{ summary.headline }}</p>
    <p v-if="view.late" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">已过收盘：本次盘中信号的订单无法当日执行。</p>

    <dl class="grid grid-cols-2 gap-3 text-sm md:grid-cols-5">
      <div class="rounded border border-gray-200 px-3 py-2">
        <dt class="text-xs text-gray-500">组合市值</dt>
        <dd class="font-medium">{{ fmtMoney(summary.portfolio_value) }}</dd>
      </div>
      <div class="rounded border border-gray-200 px-3 py-2">
        <dt class="text-xs text-gray-500">净值</dt>
        <dd class="font-medium">{{ fmtNum(summary.nav) }}</dd>
      </div>
      <div class="rounded border border-gray-200 px-3 py-2">
        <dt class="text-xs text-gray-500">起始以来</dt>
        <dd class="font-medium" :class="returnSinceStart >= 0 ? 'text-red-600' : 'text-green-600'">{{ fmtWeight(returnSinceStart) }}</dd>
      </div>
      <div class="rounded border border-gray-200 px-3 py-2">
        <dt class="text-xs text-gray-500">现金</dt>
        <dd class="font-medium">{{ fmtMoney(summary.cash) }}</dd>
      </div>
      <div class="rounded border border-gray-200 px-3 py-2">
        <dt class="text-xs text-gray-500">截至</dt>
        <dd class="font-medium">
          {{ view.as_of }}
          <span v-if="view.synthesized_last_day" class="ml-1 rounded bg-purple-100 px-1 text-xs text-purple-700">盘中合成 {{ view.cutoff }}</span>
        </dd>
      </div>
    </dl>

    <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
      <div>
        <h4 class="mb-1 text-xs font-medium text-gray-500">目标持仓（{{ OUTCOME_LABELS[summary.outcome] ?? summary.outcome }}）</h4>
        <table class="w-full text-sm">
          <tbody>
            <tr v-for="r in targets" :key="r.code" class="border-t border-gray-100">
              <td class="py-1"><CodeLink :code="r.code" :name="r.name" :type="r.type" :market="marketOf(r.code)" part="code" /></td>
              <td class="py-1"><CodeLink :code="r.code" :name="r.name" :type="r.type" :market="marketOf(r.code)" part="name" /></td>
              <td class="py-1 text-right">{{ fmtPct(r.target_weight_pct) }}</td>
            </tr>
            <tr v-if="targets.length === 0" class="border-t border-gray-100">
              <td colspan="2" class="py-1 font-medium">目标空仓</td>
              <td class="py-1 text-right">100%</td>
            </tr>
            <tr v-else-if="targetCash > 1e-9" class="border-t border-gray-100 text-gray-500">
              <td colspan="2" class="py-1">目标现金</td>
              <td class="py-1 text-right">{{ fmtWeight(targetCash) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div>
        <h4 class="mb-1 text-xs font-medium text-gray-500">
          实际持仓
          <span v-if="targets.length === 0 && positions.length" class="ml-1 text-amber-600">（目标空仓 · 仍持有，待卖出）</span>
        </h4>
        <table class="w-full text-sm">
          <thead class="text-left text-xs text-gray-400">
            <tr><th class="py-1">代码</th><th>股数</th><th>成本</th><th>价格</th><th>市值</th><th class="text-right">权重</th></tr>
          </thead>
          <tbody>
            <tr v-for="r in positions" :key="r.code" class="border-t border-gray-100">
              <td class="py-1"><CodeLink :code="r.code" :name="r.name" :type="r.type" :market="marketOf(r.code)" /></td>
              <td>{{ fmtShares(r.shares) }}</td>
              <td>{{ fmtNum(r.average_cost) }}</td>
              <td>{{ fmtNum(r.price) }}</td>
              <td>{{ fmtMoney(r.value) }}</td>
              <td class="text-right">{{ fmtPct(r.actual_weight_pct) }}</td>
            </tr>
            <tr class="border-t border-gray-100 text-gray-500">
              <td colspan="5" class="py-1">实际现金</td>
              <td class="text-right">{{ fmtWeight(actualCash) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div>
      <h4 class="mb-1 text-xs font-medium text-gray-500">
        最新决策订单
        <span v-if="estimated" class="ml-1 text-blue-600">（预估：下一交易日成交，按最新收盘价估算）</span>
      </h4>
      <StrategyOrderTable :rows="rows" />
    </div>

    <ul class="list-disc space-y-0.5 pl-5 text-xs text-gray-500">
      <li v-for="note in summary.notes" :key="note">{{ note }}</li>
    </ul>
  </section>
</template>
