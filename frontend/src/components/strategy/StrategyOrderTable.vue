<script setup lang="ts">
import { computed } from "vue"
import type { StrategyCodeRow } from "../../api/strategies"
import { fmtMoney, fmtNum, fmtShares } from "../../utils/strategyFormat"
import CodeLink from "./CodeLink.vue"

// The orders of one decision: side, shares (filled / requested when partial), price, amount, status.
// A close-mode order still waiting for the next session shows the estimate's price and amount.
const props = defineProps<{ rows: StrategyCodeRow[] }>()

const orders = computed(() => props.rows.filter((r) => r.order_status !== null))

function orderPrice(r: StrategyCodeRow): string {
  return fmtNum(r.order_estimated ? r.estimate_price : r.order_price, 4)
}

function statusClass(status: string | null): string {
  if (status === "rejected") return "text-red-600"
  if (status === "partial") return "text-amber-600"
  if (status === "pending") return "text-blue-600"
  return "text-gray-700"
}
</script>

<template>
  <p v-if="orders.length === 0" class="text-sm text-gray-500">无需调仓</p>
  <table v-else class="w-full text-sm">
    <thead class="text-left text-xs text-gray-400">
      <tr><th class="py-1">代码</th><th>操作</th><th>方向</th><th>股数</th><th>价格</th><th>金额</th><th>状态</th></tr>
    </thead>
    <tbody>
      <tr v-for="r in orders" :key="r.code" class="border-t border-gray-100">
        <td class="py-1"><CodeLink :code="r.code" :name="r.name" :type="r.type" /></td>
        <td>{{ r.action }}</td>
        <td>{{ r.order_side ?? "—" }}</td>
        <td>
          {{ fmtShares(r.order_shares) }}
          <span v-if="r.order_status === 'partial'" class="text-xs text-gray-400">/ {{ fmtShares(r.order_requested_shares) }}</span>
        </td>
        <td>{{ orderPrice(r) }}</td>
        <td>{{ fmtMoney(r.order_value) }}</td>
        <td :class="statusClass(r.order_status)">{{ r.order_status_text }}</td>
      </tr>
    </tbody>
  </table>
</template>
