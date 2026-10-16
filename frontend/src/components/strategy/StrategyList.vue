<script setup lang="ts">
import type { Strategy, StrategyPreset } from "../../api/strategies"
import type { RunNowState } from "../../composables/useStrategies"
import {
  RUN_STATUS_LABELS,
  fmtNum,
  presetLabel,
  signalTimeLabel,
} from "../../utils/strategyFormat"

// The strategy table: one row per strategy with its last run; every action is emitted.
const props = defineProps<{
  strategies: Strategy[]
  selectedId: number | null
  presets: StrategyPreset[]
  runNow: Record<number, RunNowState>
}>()

const emit = defineEmits<{
  select: [id: number]
  create: []
  edit: [strategy: Strategy]
  run: [strategy: Strategy]
  toggle: [strategy: Strategy]
  delete: [strategy: Strategy]
}>()

function poolText(s: Strategy): string {
  if (s.pool_kind === "preset") return `预设池 ${props.presets.find((p) => p.key === s.preset)?.pool.length ?? "?"} 只`
  if (s.pool_kind === "list") return `列表 ${s.pool_codes.length} 只`
  if (s.group_missing) return "分组已删除"
  return `分组 ${s.group_name ?? `#${s.group_id}`}${s.group_owned ? "" : "（非本人分组）"}`
}

function lastRunText(s: Strategy): string {
  const run = s.last_run
  if (!run) return "未运行"
  const parts = [RUN_STATUS_LABELS[run.status] ?? run.status]
  if (run.as_of) parts.push(run.as_of)
  if (run.nav !== null) parts.push(`净值 ${fmtNum(run.nav)}`)
  return parts.join(" · ")
}

function lastRunClass(s: Strategy): string {
  const status = s.last_run?.status
  if (status === "error") return "text-red-600"
  if (status === "skipped") return "text-amber-600"
  return "text-gray-600"
}

function waiting(s: Strategy): boolean {
  return props.runNow[s.id]?.phase === "waiting"
}
</script>

<template>
  <section class="rounded-lg border border-gray-200">
    <header class="flex items-center justify-between border-b border-gray-100 px-4 py-3">
      <h3 class="text-sm font-medium text-gray-900">策略列表</h3>
      <button
        type="button"
        class="rounded bg-blue-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-700"
        @click="emit('create')"
      >
        ＋ 新建策略
      </button>
    </header>
    <p v-if="strategies.length === 0" class="px-4 py-6 text-sm text-gray-500">暂无策略。</p>
    <div v-else class="overflow-x-auto">
      <table class="min-w-full text-sm">
        <thead class="bg-gray-50 text-left text-xs text-gray-500">
          <tr>
            <th class="px-3 py-2 font-medium">名称</th>
            <th class="px-3 py-2 font-medium">预设</th>
            <th class="px-3 py-2 font-medium">标的池</th>
            <th class="px-3 py-2 font-medium">起始日</th>
            <th class="px-3 py-2 font-medium">信号</th>
            <th class="px-3 py-2 font-medium">最近运行</th>
            <th class="px-3 py-2 font-medium">告警</th>
            <th class="px-3 py-2 font-medium">状态</th>
            <th class="px-3 py-2 font-medium">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="s in strategies"
            :key="s.id"
            class="cursor-pointer border-t border-gray-100 hover:bg-blue-50/40"
            :class="s.id === selectedId ? 'bg-blue-50' : ''"
            @click="emit('select', s.id)"
          >
            <td class="px-3 py-2 font-medium text-gray-900">{{ s.name }}</td>
            <td class="px-3 py-2 text-gray-600">{{ presetLabel(presets, s.preset) }}</td>
            <td class="px-3 py-2" :class="s.group_missing ? 'text-red-600' : 'text-gray-600'">{{ poolText(s) }}</td>
            <td class="px-3 py-2 text-gray-600">{{ s.start_date }}</td>
            <td class="px-3 py-2 text-gray-600">{{ signalTimeLabel(s.signal_time) }}</td>
            <td class="px-3 py-2" :class="lastRunClass(s)">{{ lastRunText(s) }}</td>
            <td class="px-3 py-2 text-gray-600">{{ s.alert_enabled ? "开" : "关" }}</td>
            <td class="px-3 py-2">
              <span
                class="rounded px-2 py-0.5 text-xs"
                :class="s.enabled ? 'bg-green-100 text-green-700' : 'bg-gray-100 text-gray-500'"
              >
                {{ s.enabled ? "启用" : "停用" }}
              </span>
            </td>
            <td class="px-3 py-2" @click.stop>
              <div class="flex flex-wrap gap-1">
                <button
                  type="button"
                  class="rounded border border-blue-300 px-2 py-0.5 text-xs text-blue-600 disabled:opacity-50"
                  :disabled="waiting(s)"
                  @click="emit('run', s)"
                >
                  {{ waiting(s) ? "等待中…" : "立即运行" }}
                </button>
                <button type="button" class="rounded border border-gray-300 px-2 py-0.5 text-xs text-gray-700" @click="emit('edit', s)">编辑</button>
                <button type="button" class="rounded border border-gray-300 px-2 py-0.5 text-xs text-gray-700" @click="emit('toggle', s)">
                  {{ s.enabled ? "停用" : "启用" }}
                </button>
                <button type="button" class="rounded border border-red-300 px-2 py-0.5 text-xs text-red-600" @click="emit('delete', s)">删除</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>
