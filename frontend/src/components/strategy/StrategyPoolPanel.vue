<script setup lang="ts">
import { shallowRef } from "vue"
import { type StrategyPreset, strategyErrorMessage } from "../../api/strategies"
import {
  type StrategyPool,
  type StrategyPoolInput,
  createStrategyPool,
  deleteStrategyPool,
  updateStrategyPool,
} from "../../api/strategyPools"
import { formatLocalDateTime } from "../../utils/datetime"
import { strategyDetailRoute } from "../../utils/strategyRoutes"
import StrategyPoolDialog from "./StrategyPoolDialog.vue"

// The 标的池 tab: strategy pools (global) with create / edit / delete; the parent reloads on `changed`.
// A plain click on a strategy using a pool asks the page to show its detail (`open`, stepping through
// that pool's strategies); the link still opens the detail page in a new tab on middle/Ctrl+click.
defineProps<{ pools: StrategyPool[]; presets: StrategyPreset[] }>()
const emit = defineEmits<{ changed: []; open: [strategyId: number, navIds: number[]] }>()

const dialog = shallowRef<{ initial: StrategyPool | null } | null>(null)
const saving = shallowRef(false)
const formError = shallowRef("")
const error = shallowRef("")

function open(initial: StrategyPool | null): void {
  formError.value = ""
  dialog.value = { initial }
}

async function submit(pool: StrategyPoolInput): Promise<void> {
  saving.value = true
  formError.value = ""
  try {
    const id = dialog.value?.initial?.id
    if (id === undefined) await createStrategyPool(pool)
    else await updateStrategyPool(id, pool)
    dialog.value = null
    emit("changed")
  } catch (err) {
    formError.value = strategyErrorMessage(err, "保存失败")
  } finally {
    saving.value = false
  }
}

async function remove(pool: StrategyPool): Promise<void> {
  if (!window.confirm(`删除标的池「${pool.name}」？`)) return
  error.value = ""
  try {
    await deleteStrategyPool(pool.id)
    emit("changed")
  } catch (err) {
    error.value = strategyErrorMessage(err, "删除失败")
  }
}
</script>

<template>
  <section class="rounded-lg border border-gray-200">
    <header class="flex items-center justify-between border-b border-gray-100 px-4 py-3">
      <h3 class="text-sm font-medium text-gray-900">标的池</h3>
      <button
        type="button"
        class="rounded bg-blue-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-700"
        @click="open(null)"
      >
        ＋ 新建标的池
      </button>
    </header>
    <p v-if="error" class="mx-4 mt-3 rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>
    <p v-if="pools.length === 0" class="px-4 py-6 text-sm text-gray-500">暂无标的池。新建后可在策略中选择「自定义标的池」。</p>
    <div v-else class="overflow-x-auto">
      <table class="min-w-full text-sm">
        <thead class="bg-gray-50 text-left text-xs text-gray-500">
          <tr>
            <th class="px-3 py-2 font-medium">名称</th>
            <th class="px-3 py-2 font-medium">标的数</th>
            <th class="px-3 py-2 font-medium">使用中的策略</th>
            <th class="px-3 py-2 font-medium">更新时间</th>
            <th class="px-3 py-2 font-medium">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="p in pools" :key="p.id" class="border-t border-gray-100 hover:bg-blue-50/40">
            <td class="px-3 py-2 font-medium text-gray-900">{{ p.name }}</td>
            <td class="px-3 py-2 text-gray-600">{{ p.members.length }}</td>
            <td class="px-3 py-2 text-gray-600">
              <span v-if="!p.used_by.length" class="text-gray-400">—</span>
              <span v-for="(s, i) in p.used_by" :key="s.id">
                <router-link v-slot="{ href }" :to="strategyDetailRoute(s.id)" custom>
                  <a
                    :href="href"
                    class="text-gray-700 hover:text-blue-700"
                    @click.left.exact.prevent="emit('open', s.id, p.used_by.map((u) => u.id))"
                  >{{ s.name }}</a>
                </router-link><span v-if="i < p.used_by.length - 1">、</span>
              </span>
            </td>
            <td class="px-3 py-2 text-gray-600">{{ formatLocalDateTime(p.updated_at) }}</td>
            <td class="px-3 py-2">
              <div class="flex flex-wrap gap-1">
                <button type="button" class="rounded border border-gray-300 px-2 py-0.5 text-xs text-gray-700 hover:bg-gray-50" @click="open(p)">编辑</button>
                <button
                  type="button"
                  class="rounded border border-red-200 px-2 py-0.5 text-xs text-red-600 hover:bg-red-50 disabled:opacity-40"
                  :disabled="p.used_by.length > 0"
                  :title="p.used_by.length ? '正被策略使用，不能删除' : undefined"
                  @click="remove(p)"
                >
                  删除
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <StrategyPoolDialog
      v-if="dialog"
      :presets="presets"
      :initial="dialog.initial"
      :saving="saving"
      :server-error="formError"
      @save="submit"
      @close="dialog = null"
    />
  </section>
</template>
