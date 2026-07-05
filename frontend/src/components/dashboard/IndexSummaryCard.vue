<script setup lang="ts">
import type { QuoteSnapshot } from "../../api/quote"

defineProps<{ label: string; snapshot: QuoteSnapshot | null; loading?: boolean }>()

function fmt(value: number | null, digits = 2): string {
  return value == null || Number.isNaN(value) ? "—" : value.toFixed(digits)
}

// A-share convention: red for up, green for down.
const isUp = (value: number | null) => (value ?? 0) >= 0
</script>

<template>
  <div class="rounded-lg border border-gray-200 bg-white p-3 md:p-4">
    <p class="text-sm text-gray-500">{{ snapshot?.name || label }}</p>
    <p v-if="loading" class="mt-1 text-xl font-semibold text-gray-300 md:text-2xl">—</p>
    <template v-else-if="snapshot && snapshot.price != null">
      <p class="mt-1 text-xl font-semibold text-gray-900 md:text-2xl">{{ fmt(snapshot.price) }}</p>
      <p
        :class="[
          'mt-1 text-sm font-medium',
          isUp(snapshot.change) ? 'text-red-600' : 'text-green-600',
        ]"
      >
        {{ isUp(snapshot.change) ? "+" : "" }}{{ fmt(snapshot.change) }}
        ({{ isUp(snapshot.change_pct) ? "+" : ""
        }}{{ fmt((snapshot.change_pct ?? 0) * 100) }}%)
      </p>
    </template>
    <p v-else class="mt-1 text-sm text-gray-400">暂无数据</p>
  </div>
</template>
