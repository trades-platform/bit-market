<script setup lang="ts">
import { ref } from "vue"
import type { PoolEntry, StrategyPreset } from "../../api/strategies"
import type { StrategyPool, StrategyPoolInput } from "../../api/strategyPools"
import StrategyPoolMembersEditor from "./StrategyPoolMembersEditor.vue"

// Create/edit form for a strategy pool. Saving is the parent's job (it shows the server's message
// back through `serverError`).
const props = defineProps<{
  presets: StrategyPreset[]
  initial?: StrategyPool | null
  saving?: boolean
  serverError?: string
}>()
const emit = defineEmits<{ save: [pool: StrategyPoolInput]; close: [] }>()

const name = ref(props.initial?.name ?? "")
const members = ref<PoolEntry[]>(props.initial?.members.map((m) => ({ ...m })) ?? [])

function submit(): void {
  emit("save", { name: name.value.trim(), members: members.value })
}

function close(): void {
  if (!props.saving) emit("close")
}
</script>

<template>
  <div
    class="fixed inset-0 z-40 flex items-start justify-center overflow-y-auto bg-black/40 p-4 sm:items-center"
    role="dialog"
    aria-modal="true"
    @click.self="close"
    @keydown.esc="close"
  >
    <form class="w-full max-w-2xl rounded-lg bg-white shadow-xl" @submit.prevent="submit">
      <header class="flex items-center justify-between border-b border-gray-100 px-5 py-3">
        <h3 class="text-base font-medium text-gray-900">{{ initial ? `编辑标的池 · ${initial.name}` : "新建标的池" }}</h3>
        <button type="button" class="text-gray-400 hover:text-gray-600" aria-label="关闭" :disabled="saving" @click="close">✕</button>
      </header>

      <div class="max-h-[75vh] space-y-4 overflow-y-auto px-5 py-4 text-sm">
        <p v-if="initial?.used_by.length" class="rounded bg-amber-50 px-3 py-2 text-xs text-amber-800">
          正被策略使用：{{ initial.used_by.map((s) => s.name).join("、") }}。修改成员不会清空这些策略的模拟账户，
          下次运行按新成员续算（移出但仍持有的标的按规则卖出）。
        </p>
        <label class="block">
          <span class="text-gray-700">名称</span>
          <input v-model="name" required maxlength="255" class="mt-1 w-full rounded border border-gray-300 px-3 py-2" />
        </label>
        <fieldset class="rounded border border-gray-200 p-3">
          <legend class="px-1 text-gray-700">标的（{{ members.length }}）</legend>
          <StrategyPoolMembersEditor v-model="members" :presets="presets" />
        </fieldset>
      </div>

      <footer class="flex items-center gap-3 border-t border-gray-100 px-5 py-3">
        <p v-if="serverError" class="mr-auto rounded bg-red-50 px-3 py-1.5 text-sm text-red-700">{{ serverError }}</p>
        <span v-else class="mr-auto" />
        <button type="button" class="rounded border border-gray-300 px-4 py-2 text-sm text-gray-600 disabled:opacity-50" :disabled="saving" @click="close">取消</button>
        <button type="submit" class="rounded bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50" :disabled="saving">
          {{ saving ? "保存中…" : "保存" }}
        </button>
      </footer>
    </form>
  </div>
</template>
