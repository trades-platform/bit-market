<script setup lang="ts">
import { ref, watch } from "vue"
import type { StrategyPreset, StrategyRun, StrategyRunDetail } from "../../api/strategies"
import { formatLocalDateTime } from "../../utils/datetime"
import { ALERT_STATUS_LABELS, OUTCOME_LABELS, RUN_STATUS_LABELS, TRIGGER_LABELS, fmtNum } from "../../utils/strategyFormat"
import StrategyRunDetailPanel from "./StrategyRunDetailPanel.vue"

// Run history, newest first; expanding a run asks the parent for its stored detail (fetched once).
const props = defineProps<{
  runs: StrategyRun[]
  details: Record<number, StrategyRunDetail>
  detailErrors: Record<number, string>
  hasMore: boolean
  loading: boolean
  highlightRunId: number | null
  presets?: StrategyPreset[]
}>()
const emit = defineEmits<{ "load-more": []; expand: [runId: number] }>()

const expanded = ref<Set<number>>(new Set())

// An expanded run whose detail is missing (e.g. a failed fetch was cleared by a refresh) asks again,
// so a refresh never leaves an expanded row stuck on 加载中….
watch(
  () => [props.runs, props.details, props.detailErrors] as const,
  () => {
    for (const id of expanded.value) {
      if (!props.details[id] && !props.detailErrors[id] && props.runs.some((r) => r.id === id)) emit("expand", id)
    }
  },
)

function toggle(run: StrategyRun): void {
  const next = new Set(expanded.value)
  if (next.has(run.id)) next.delete(run.id)
  else {
    next.add(run.id)
    if (!props.details[run.id]) emit("expand", run.id)
  }
  expanded.value = next
}

function statusClass(run: StrategyRun): string {
  if (run.status === "error") return "text-red-600"
  if (run.status === "skipped") return "text-amber-600"
  return "text-green-700"
}

function alertClass(run: StrategyRun): string {
  if (run.alert_status === "failed") return "text-red-600"
  if (run.alert_status === "partial" || run.alert_status === "dispatching") return "text-amber-600"
  return "text-gray-600"
}

const KIND_LABELS: Record<string, string> = { bootstrap: "首次回放", advance: "续算", preview: "预览" }

function kindText(run: StrategyRun): string {
  const label = KIND_LABELS[run.run_kind ?? ""] ?? run.run_kind ?? ""
  return run.days_committed ? `${label} · 入账 ${run.days_committed} 天` : `${label} · 未入账`
}

function channelText(run: StrategyRun): string {
  return Object.entries(run.alert_channels ?? {})
    .map(([name, result]) => `${name === "*" ? "全部" : name}: ${result === "ok" ? "成功" : result}`)
    .join("；")
}
</script>

<template>
  <div>
    <p class="mb-2 text-xs text-gray-500">
      首次运行从起始日回放并保存每日状态，之后每次运行只续算新的交易日；盘中信号在截止时间入账后即为最终结果，次日不再按官方收盘重算。
    </p>
    <div class="overflow-x-auto">
      <table class="min-w-full text-sm">
        <thead class="bg-gray-50 text-left text-xs whitespace-nowrap text-gray-500">
          <tr>
            <th class="px-2 py-1" />
            <th class="px-2 py-1">时间</th>
            <th class="px-2 py-1">触发</th>
            <th class="px-2 py-1">状态</th>
            <th class="px-2 py-1">截至</th>
            <th class="px-2 py-1">信号</th>
            <th class="px-2 py-1">结果</th>
            <th class="px-2 py-1">净值</th>
            <th class="px-2 py-1">订单</th>
            <th class="px-2 py-1">告警</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="run in runs" :key="run.id">
            <tr
              class="cursor-pointer border-t border-gray-100 hover:bg-gray-50"
              :class="run.id === highlightRunId ? 'bg-yellow-50 ring-1 ring-yellow-300' : ''"
              @click="toggle(run)"
            >
              <td class="px-2 py-1 text-gray-400">{{ expanded.has(run.id) ? "▾" : "▸" }}</td>
              <td class="px-2 py-1 whitespace-nowrap">{{ formatLocalDateTime(run.started_at) }}</td>
              <td class="px-2 py-1 whitespace-nowrap">
                {{ TRIGGER_LABELS[run.trigger] ?? run.trigger }}
                <span v-if="run.run_kind" class="block text-xs text-gray-400">{{ kindText(run) }}</span>
              </td>
              <td class="px-2 py-1 whitespace-nowrap" :class="statusClass(run)">
                {{ RUN_STATUS_LABELS[run.status] ?? run.status }}
                <span v-if="run.error" class="block max-w-xs truncate text-xs" :title="run.error">{{ run.error }}</span>
              </td>
              <td class="px-2 py-1 whitespace-nowrap">{{ run.as_of ?? "—" }}</td>
              <td class="px-2 py-1 whitespace-nowrap">
                {{ run.signal_basis ?? "—" }}
                <span v-if="run.late" class="ml-1 rounded bg-red-100 px-1 text-xs text-red-700">已过收盘</span>
              </td>
              <td class="px-2 py-1 whitespace-nowrap">{{ run.outcome ? OUTCOME_LABELS[run.outcome] ?? run.outcome : "—" }}</td>
              <td class="px-2 py-1 whitespace-nowrap">{{ fmtNum(run.nav) }}</td>
              <td class="px-2 py-1 whitespace-nowrap">{{ run.order_count ?? "—" }}</td>
              <td class="px-2 py-1" :class="alertClass(run)">
                {{ ALERT_STATUS_LABELS[run.alert_status] ?? run.alert_status }}
                <span v-if="channelText(run)" class="block text-xs text-gray-500">{{ channelText(run) }}</span>
              </td>
            </tr>
            <tr v-if="expanded.has(run.id)" class="bg-gray-50/60">
              <td />
              <td colspan="9" class="px-2 py-2 text-xs">
                <p v-if="detailErrors[run.id]" class="text-red-600">{{ detailErrors[run.id] }}</p>
                <p v-else-if="!details[run.id]" class="text-gray-500">加载中…</p>
                <StrategyRunDetailPanel v-else :result="details[run.id].result" :presets="presets" />
              </td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>
    <p v-if="!runs.length && !loading" class="py-3 text-sm text-gray-500">暂无运行记录。</p>
    <div class="mt-2 flex items-center gap-2">
      <button
        v-if="hasMore"
        type="button"
        class="rounded border border-gray-300 px-3 py-1 text-xs text-gray-700 disabled:opacity-50"
        :disabled="loading"
        @click="emit('load-more')"
      >
        加载更早记录
      </button>
      <span v-if="loading" class="text-xs text-gray-400">加载中…</span>
    </div>
  </div>
</template>
