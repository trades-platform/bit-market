<script setup lang="ts">
import type { StockQuote } from "../../mock/market"

defineProps<{ title: string; stocks: readonly StockQuote[] }>()
</script>

<template>
  <div class="rounded-lg border border-gray-200 bg-white p-4">
    <h3 class="mb-3 text-sm font-semibold text-gray-700">{{ title }}</h3>
    <ul class="space-y-2">
      <li
        v-for="stock in stocks"
        :key="stock.symbol"
        class="flex items-center justify-between text-sm"
      >
        <div>
          <span class="font-medium text-gray-900">{{ stock.name }}</span>
          <span class="ml-2 text-gray-400">{{ stock.symbol }}</span>
        </div>
        <div class="text-right">
          <span class="text-gray-900">{{ stock.price.toFixed(2) }}</span>
          <span
            :class="[
              'ml-2 font-medium',
              stock.changePercent >= 0 ? 'text-red-600' : 'text-green-600',
            ]"
          >
            {{ stock.changePercent >= 0 ? "+" : "" }}{{ stock.changePercent.toFixed(2) }}%
          </span>
        </div>
      </li>
    </ul>
  </div>
</template>
