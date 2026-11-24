<script setup lang="ts">
import type { Strategy } from "../../api/strategies"

// A strategy's title row (name, status, actions), shared by the detail page and the detail dialog.
// It grows to fill its row (`flex-1`), so a host can pin its own controls after it.
defineProps<{ strategy: Strategy; waiting: boolean; editLoading?: boolean }>()
const emit = defineEmits<{ run: []; edit: []; toggle: []; reload: [] }>()
</script>

<template>
  <div class="flex min-w-0 flex-1 flex-wrap items-center gap-x-3 gap-y-2">
    <h2 class="min-w-0 max-w-full truncate text-lg font-medium text-gray-900" :title="strategy.name">{{ strategy.name }}</h2>
    <span
      class="shrink-0 rounded px-2 py-0.5 text-xs"
      :class="strategy.enabled ? 'bg-green-100 text-green-700' : 'bg-gray-100 text-gray-500'"
    >
      {{ strategy.enabled ? "启用" : "停用" }}
    </span>
    <div class="ml-auto flex flex-wrap gap-1">
      <button
        type="button"
        class="min-w-16 rounded border border-blue-300 px-2 py-1 text-xs text-blue-600 disabled:opacity-50"
        :disabled="waiting"
        @click="emit('run')"
      >
        {{ waiting ? "等待中…" : "立即运行" }}
      </button>
      <button
        type="button"
        class="rounded border border-gray-300 px-2 py-1 text-xs text-gray-700 disabled:opacity-50"
        :disabled="editLoading"
        @click="emit('edit')"
      >
        {{ editLoading ? "加载中…" : "编辑" }}
      </button>
      <button type="button" class="rounded border border-gray-300 px-2 py-1 text-xs text-gray-700" @click="emit('toggle')">
        {{ strategy.enabled ? "停用" : "启用" }}
      </button>
      <button type="button" class="rounded border border-gray-300 px-2 py-1 text-xs text-gray-700" @click="emit('reload')">刷新</button>
    </div>
  </div>
</template>
