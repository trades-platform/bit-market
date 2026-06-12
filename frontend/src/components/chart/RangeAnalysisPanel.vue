<script setup lang="ts">
import { computed } from "vue"
import type { RangeStats } from "./types"

const props = defineProps<{ stats: RangeStats | null }>()

const hasData = computed(() => !!props.stats && props.stats.count > 0)
</script>

<template>
  <div class="rounded-lg border border-gray-200 bg-white p-4 text-sm">
    <p class="mb-3 font-medium text-gray-700">区间分析</p>
    <p v-if="!hasData" class="text-gray-400">缩放图表以选择分析区间</p>
    <dl v-else-if="stats" class="grid grid-cols-2 gap-x-4 gap-y-2">
      <div>
        <dt class="text-gray-500">区间</dt>
        <dd class="text-gray-900">{{ stats.start }} ~ {{ stats.end }}</dd>
      </div>
      <div>
        <dt class="text-gray-500">交易日</dt>
        <dd class="text-gray-900">{{ stats.count }}</dd>
      </div>
      <div>
        <dt class="text-gray-500">涨跌幅</dt>
        <dd :class="stats.change_percent >= 0 ? 'text-red-600' : 'text-green-600'">
          {{ stats.change_percent >= 0 ? "+" : "" }}{{ stats.change_percent.toFixed(2) }}%
        </dd>
      </div>
      <div>
        <dt class="text-gray-500">振幅</dt>
        <dd class="text-gray-900">{{ stats.amplitude_percent.toFixed(2) }}%</dd>
      </div>
      <div>
        <dt class="text-gray-500">均价</dt>
        <dd class="text-gray-900">{{ stats.average_price.toFixed(2) }}</dd>
      </div>
      <div>
        <dt class="text-gray-500">成交量</dt>
        <dd class="text-gray-900">{{ stats.total_volume.toLocaleString() }}</dd>
      </div>
      <div>
        <dt class="text-gray-500">最高</dt>
        <dd class="text-gray-900">{{ stats.high.toFixed(2) }}</dd>
      </div>
      <div>
        <dt class="text-gray-500">最低</dt>
        <dd class="text-gray-900">{{ stats.low.toFixed(2) }}</dd>
      </div>
    </dl>
  </div>
</template>
