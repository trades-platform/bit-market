<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue"
import type { Strategy, StrategyMeta } from "../../api/strategies"
import type { RunNowState } from "../../composables/useStrategies"
import type { StrategyReplay } from "../../composables/useStrategyReplay"
import { lastRunClass, lastRunText, poolText, presetLabel, signalTimeLabel } from "../../utils/strategyFormat"
import { STRATEGY_TABS, type StrategyTab } from "../../utils/strategyRoutes"
import StrategyNavPanel from "./StrategyNavPanel.vue"
import type { CalendarTab } from "./StrategyReturnCalendar.vue"
import StrategyPositions from "./StrategyPositions.vue"
import StrategyRunTable from "./StrategyRunTable.vue"
import StrategyScoresPanel from "./StrategyScoresPanel.vue"

// Everything below a strategy's title row, shared by the detail page and the detail dialog: its
// settings, the run-now notice, the sub-tabs (with the 区间 picker) and their panels.
//
// The host owns the data: the tab and window (`tab`/`days`, so it decides what to keep), and the
// replay (`useStrategyReplay`, so it can start loading before the strategy itself arrives). The
// view state that only makes sense for one strategy (selected day, hidden codes, calendar month) is
// kept here and reset when the strategy changes; the calendar granularity is kept, so stepping
// through strategies compares like with like.
const props = defineProps<{
  strategy: Strategy
  meta: StrategyMeta | null
  metaLoading: boolean
  metaError: string
  notice: RunNowState | null
  replay: StrategyReplay
  highlightRunId: number | null
}>()
const tab = defineModel<StrategyTab>("tab", { required: true })
const days = defineModel<number | null>("days", { required: true })
const emit = defineEmits<{ showRun: [runId: number]; dismissNotice: []; retryMeta: [] }>()

const WINDOWS = [
  { value: null, label: "自起始日" },
  { value: 250, label: "近 250 日" },
  { value: 120, label: "近 120 日" },
  { value: 60, label: "近 60 日" },
]

// Refs of the host's replay, unwrapped by the template.
const {
  replay,
  replayLoading,
  replayError,
  replayEmpty,
  replayComplete,
  runs,
  hasMoreRuns,
  runsLoading,
  runsError,
  details,
  detailErrors,
  loadMoreRuns,
  loadDetail,
} = props.replay

const preset = computed(() => props.meta?.presets.find((p) => p.key === props.strategy.preset) ?? null)
const poolWarning = computed(() =>
  props.strategy.pool_missing
    ? "标的池已删除：请编辑策略，重新选择标的池。"
    : props.strategy.pool_size === 0
      ? "标的池为空：请在「标的池」中添加标的。"
      : "",
)

const selectedDate = shallowRef<string | null>(null)
const hiddenCodes = ref<Set<string>>(new Set())
const calendarTab = shallowRef<CalendarTab>("daily")
/** The return calendar's month; null (or one outside the window) shows the latest. */
const calendarMonth = shallowRef<string | null>(null)
const windowLabel = computed(() => WINDOWS.find((w) => w.value === days.value)?.label ?? "")

/**
 * The NAV before the window's first day: 1.0 (the initial capital) when the window holds the whole
 * stored history, which always starts at the strategy's first day; unknown for a cut window. Whether
 * earlier days exist is known from the replay (it fetches one day more than the window).
 */
const navBase = computed(() => (replay.value && replayComplete.value ? 1 : null))

/** The run table keeps its expanded rows: mounted on its first visit, then only hidden. */
const runsMounted = shallowRef(false)
watch(tab, (t) => (runsMounted.value ||= t === "runs"), { immediate: true })

watch(
  () => props.strategy.id,
  () => {
    selectedDate.value = null
    hiddenCodes.value = new Set()
    calendarMonth.value = null
  },
)
// An edit (or a toggle, or a run) changes `updated_at`: reload the history, as an edit may have reset it.
watch(
  () => [props.strategy.id, props.strategy.updated_at] as const,
  ([id, at], [prevId, prevAt]) => {
    if (id === prevId && at !== prevAt) void props.replay.refresh()
  },
)
</script>

<template>
  <div class="space-y-4">
    <dl class="flex flex-wrap gap-x-6 gap-y-1 text-xs">
      <div v-if="strategy.category" class="flex gap-1"><dt class="text-gray-400">分类</dt><dd class="text-gray-700">{{ strategy.category }}</dd></div>
      <div class="flex gap-1">
        <dt class="text-gray-400">预设</dt>
        <dd class="text-gray-700">
          {{ presetLabel(meta?.presets, strategy.preset) }}<span v-if="preset?.family_label" class="text-gray-400"> · {{ preset?.family_label }}</span>
        </dd>
      </div>
      <div class="flex gap-1">
        <dt class="text-gray-400">标的池</dt>
        <dd :class="strategy.pool_missing || strategy.pool_size === 0 ? 'text-red-600' : 'text-gray-700'">{{ poolText(strategy, meta?.presets ?? []) }}</dd>
      </div>
      <div class="flex gap-1"><dt class="text-gray-400">信号</dt><dd class="text-gray-700">{{ signalTimeLabel(strategy.signal_time) }}</dd></div>
      <div class="flex gap-1"><dt class="text-gray-400">起始日</dt><dd class="text-gray-700">{{ strategy.start_date }}</dd></div>
      <div class="flex gap-1"><dt class="text-gray-400">告警</dt><dd class="text-gray-700">{{ strategy.alert_enabled ? "开" : "关" }}</dd></div>
      <div class="flex gap-1"><dt class="text-gray-400">最近运行</dt><dd :class="lastRunClass(strategy)">{{ lastRunText(strategy) }}</dd></div>
    </dl>

    <div v-if="metaError && !meta" class="flex items-center gap-2 rounded bg-red-50 px-3 py-2 text-sm text-red-700">
      <span>{{ metaError }}（预设名称与评分设置暂不可用）</span>
      <button
        type="button"
        class="ml-auto rounded border border-red-300 px-2 py-0.5 text-xs disabled:opacity-50"
        :disabled="metaLoading"
        @click="emit('retryMeta')"
      >
        {{ metaLoading ? "加载中…" : "重试加载预设" }}
      </button>
    </div>

    <p
      v-if="notice"
      class="flex items-center gap-2 rounded px-3 py-2 text-sm"
      :class="{
        'bg-blue-50 text-blue-800': notice.phase === 'waiting',
        'bg-green-50 text-green-800': notice.phase === 'served',
        'bg-amber-50 text-amber-800': notice.phase === 'gave-up',
        'bg-red-50 text-red-700': notice.phase === 'failed',
      }"
    >
      <span>{{ notice.message }}</span>
      <button
        v-if="notice.phase === 'served' && notice.runId !== null && tab !== 'runs'"
        type="button"
        class="text-xs underline"
        @click="emit('showRun', notice.runId)"
      >
        查看运行记录
      </button>
      <button type="button" class="ml-auto text-xs opacity-70 hover:opacity-100" @click="emit('dismissNotice')">关闭</button>
    </p>
    <p v-if="poolWarning" class="rounded bg-amber-50 px-3 py-2 text-sm text-amber-800">{{ poolWarning }}</p>

    <nav class="flex flex-wrap items-end gap-1 border-b border-gray-200" aria-label="策略详情">
      <button
        v-for="t in STRATEGY_TABS"
        :key="t.key"
        type="button"
        :aria-current="tab === t.key ? 'page' : undefined"
        :class="[
          '-mb-px border-b-2 px-4 py-2 text-sm transition-colors',
          tab === t.key ? 'border-blue-600 font-medium text-blue-700' : 'border-transparent text-gray-600 hover:text-gray-900',
        ]"
        @click="tab = t.key"
      >
        {{ t.label }}
      </button>
      <label v-if="tab === 'nav' || tab === 'scores'" class="mb-1.5 ml-auto flex items-center gap-1 text-xs text-gray-500">
        区间
        <select v-model="days" class="rounded border border-gray-300 px-2 py-1 text-xs">
          <option v-for="w in WINDOWS" :key="String(w.value)" :value="w.value">{{ w.label }}</option>
        </select>
      </label>
    </nav>

    <div v-if="tab !== 'runs'" class="space-y-4">
      <p v-if="replayError" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ replayError }}</p>
      <p v-else-if="replayLoading" class="text-sm text-gray-500">加载每日状态…</p>
      <p v-else-if="replayEmpty" class="rounded bg-blue-50 px-3 py-2 text-sm text-blue-800">
        尚无已保存的每日状态：首次运行会从起始日回放并保存每一天，之后每次运行只计算新的交易日。
        修改预设、标的池、费用、资金、起始日、成交价或信号时间会清空状态并在下次运行时重新回放。
      </p>

      <template v-if="replay">
        <StrategyNavPanel
          v-if="tab === 'nav'"
          v-model:calendar-tab="calendarTab"
          v-model:calendar-month="calendarMonth"
          :replay="replay"
          :base="navBase"
          :window-label="windowLabel"
        />
        <!-- Waits for the metadata (the preset's scorer settings), so it draws once, not twice; if
             the metadata failed it draws without them (the banner above offers a retry). -->
        <p v-else-if="tab === 'scores' && !meta && metaLoading" class="text-sm text-gray-500">加载预设信息…</p>
        <StrategyScoresPanel
          v-else-if="tab === 'scores'"
          v-model:selected-date="selectedDate"
          v-model:hidden="hiddenCodes"
          :replay="replay"
          :preset="preset"
        />
        <StrategyPositions v-else-if="tab === 'positions'" :view="replay" />
      </template>
    </div>

    <div v-if="runsMounted" v-show="tab === 'runs'">
      <p v-if="runsError" class="mb-2 rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ runsError }}</p>
      <!-- Keyed by strategy: expanded rows belong to one strategy's runs. -->
      <StrategyRunTable
        :key="strategy.id"
        :runs="runs"
        :details="details"
        :detail-errors="detailErrors"
        :has-more="hasMoreRuns"
        :loading="runsLoading"
        :highlight-run-id="highlightRunId"
        :presets="meta?.presets ?? []"
        @load-more="loadMoreRuns"
        @expand="loadDetail"
      />
    </div>
  </div>
</template>
