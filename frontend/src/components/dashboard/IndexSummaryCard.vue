<script setup lang="ts">
import type { MarketIndex } from "../../mock/market"

defineProps<{ index: MarketIndex }>()
</script>

<template>
  <div class="rounded-lg border border-gray-200 bg-white p-4">
    <p class="text-sm text-gray-500">{{ index.name }}</p>
    <p class="mt-1 text-2xl font-semibold text-gray-900">{{ index.value.toFixed(2) }}</p>
    <p
      :class="[
        'mt-1 text-sm font-medium',
        index.change >= 0 ? 'text-red-600' : 'text-green-600',
      ]"
    >
      {{ index.change >= 0 ? "+" : "" }}{{ index.change.toFixed(2) }}
      ({{ index.change >= 0 ? "+" : "" }}{{ index.changePercent.toFixed(2) }}%)
    </p>
  </div>
</template>
