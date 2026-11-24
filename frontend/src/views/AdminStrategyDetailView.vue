<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue"
import { useRoute, useRouter } from "vue-router"
import { type EmailConfig, listEmailConfigs } from "../api/emailConfigs"
import { type StrategyDefinition, listStrategies, strategyErrorMessage } from "../api/strategies"
import { type StrategyPool, listStrategyPools } from "../api/strategyPools"
import ChartOverlay from "../components/chart/ChartOverlay.vue"
import StrategyFormDialog from "../components/strategy/StrategyFormDialog.vue"
import StrategyNavPanel from "../components/strategy/StrategyNavPanel.vue"
import type { CalendarTab } from "../components/strategy/StrategyReturnCalendar.vue"
import StrategyPositions from "../components/strategy/StrategyPositions.vue"
import StrategyRunTable from "../components/strategy/StrategyRunTable.vue"
import StrategyScoresPanel from "../components/strategy/StrategyScoresPanel.vue"
import { useStrategies } from "../composables/useStrategies"
import { useStrategyReplay } from "../composables/useStrategyReplay"
import { distinctCategories } from "../utils/strategyFilter"
import {
  lastRunClass,
  lastRunText,
  poolText,
  presetLabel,
  signalTimeLabel,
} from "../utils/strategyFormat"
import { STRATEGY_TABS, parseId, parseStamp, parseStrategyTab, strategyDetailRoute } from "../utils/strategyRoutes"

// One strategy's detail page (opened from the list in its own browser tab): a header with the
// strategy's settings and actions, then one sub-tab per view, the tab kept in `?tab=`.
//
// Everything starts at once from the route's id: the strategy, the metadata and the current tab's
// data (see useStrategyReplay) — nothing waits for another response. The metadata only names the
// preset (and feeds the 评分 tab and the form), so it never holds the page back. The edit form's own
// sources (pools, email configs, other strategies' categories) are fetched when it is opened.
const WINDOWS = [
  { value: null, label: "自起始日" },
  { value: 250, label: "近 250 日" },
  { value: 120, label: "近 120 日" },
  { value: 60, label: "近 60 日" },
]

const route = useRoute()
const router = useRouter()
const strategyId = computed(() => parseId(route.params.id as string | string[] | undefined))
const activeTab = computed(() => parseStrategyTab(route.query.tab))

const highlight = ref<{ strategyId: number; runId: number } | null>(null)
/**
 * Whether the served run still needs a history reload. Re-reading the strategy after a run usually
 * moves its `updated_at`, and the `updated_at` watch below reloads then; only when it did not move
 * (same-second stamp, failed re-read) does `onServed` reload, so a run reloads exactly once.
 */
let servedNeedsRefresh = false
const {
  strategies,
  meta,
  metaLoading,
  metaError,
  error,
  runNow,
  loadMeta,
  loadOne,
  save,
  toggle,
  requestRun,
  resumeRun,
  dismissRunNow,
} = useStrategies({
  // Only this strategy is shown: re-read it alone, not the whole list.
  refreshServed: async (id) => {
    if (id !== strategyId.value) return
    servedNeedsRefresh = false
    const before = strategy.value?.id === id ? strategy.value.updated_at : undefined
    await loadStrategy()
    // Exactly the `updated_at` watch's condition: the same strategy was shown before and after.
    const watchReloads = before !== undefined && strategy.value?.id === id && strategy.value.updated_at !== before
    servedNeedsRefresh = strategyId.value === id && !watchReloads
  },
  onServed(id, runId) {
    // Served for a strategy this page no longer shows (the route moved on while it was waited for).
    if (id !== strategyId.value) return
    highlight.value = { strategyId: id, runId }
    if (servedNeedsRefresh) void refresh()
    servedNeedsRefresh = false
    // The handed-over request is done: name its run instead, so a reload highlights it without polling.
    if ("req" in route.query) void router.replace({ query: { ...route.query, req: undefined, run: String(runId) } })
  },
})

/**
 * The strategy's load state: `missing` for a 404 (or an id that is not one), `failed` when it could not
 * be read (network, 5xx: offer a retry). A refresh that fails while the strategy is shown keeps it.
 */
const strategyState = shallowRef<"loading" | "ready" | "missing" | "failed">("loading")
const strategyError = shallowRef("")
const strategy = computed(() =>
  strategyState.value === "ready" ? strategies.value.find((s) => s.id === strategyId.value) ?? null : null,
)
const missing = computed(() => strategyState.value === "missing")
const preset = computed(() => meta.value?.presets.find((p) => p.key === strategy.value?.preset) ?? null)
const notice = computed(() => (strategy.value ? runNow.value[strategy.value.id] ?? null : null))
const waiting = computed(() => notice.value?.phase === "waiting")
/** The run served by a run-now request here, else the one named by `?run=` (the list page's link). */
const highlightRunId = computed(() =>
  highlight.value && highlight.value.strategyId === strategyId.value ? highlight.value.runId : parseId(route.query.run),
)
const poolWarning = computed(() =>
  strategy.value?.pool_missing
    ? "标的池已删除：请编辑策略，重新选择标的池。"
    : strategy.value?.pool_size === 0
      ? "标的池为空：请在「标的池」中添加标的。"
      : "",
)

// Page-level view state, so switching tabs (which unmounts the charts) loses neither.
const days = shallowRef<number | null>(null)
const selectedDate = shallowRef<string | null>(null)
const hiddenCodes = ref<Set<string>>(new Set())
const calendarTab = shallowRef<CalendarTab>("daily")
/** The return calendar's month; null (or one outside the window) shows the latest. */
const calendarMonth = shallowRef<string | null>(null)
const windowLabel = computed(() => WINDOWS.find((w) => w.value === days.value)?.label ?? "")

// Not gated on the strategy: its history and runs start together with it. While it is missing or
// failed nothing below the header renders, so their own 404/errors are never shown.
const replayId = computed(() => strategyId.value)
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
  refresh,
  loadMoreRuns,
  loadDetail,
} = useStrategyReplay(replayId, activeTab, days)

/**
 * The NAV before the window's first day: 1.0 (the initial capital) when the window holds the whole
 * stored history, which always starts at the strategy's first day; unknown for a cut window. Whether
 * earlier days exist is known from the replay (it fetches one day more than the window).
 */
const navBase = computed(() => (replay.value && replayComplete.value ? 1 : null))

/** The run table keeps its expanded rows: mounted on its first visit, then only hidden. */
const runsMounted = shallowRef(false)
watch(activeTab, (tab) => (runsMounted.value ||= tab === "runs"), { immediate: true })

watch(replayId, () => {
  selectedDate.value = null
  hiddenCodes.value = new Set()
  calendarMonth.value = null
  highlight.value = null
})
// An edit (or a toggle) changes `updated_at`: reload the history, as an edit may have reset it.
watch(
  () => [strategy.value?.id, strategy.value?.updated_at] as const,
  ([id, at], [prevId, prevAt]) => {
    if (id !== undefined && id === prevId && at !== prevAt) void refresh()
  },
)
// After the router's own title (it runs on every tab switch too).
watch(
  [() => strategy.value?.name, () => route.fullPath],
  ([name]) => (document.title = name ? `${name} · 策略详情` : "策略详情"),
)

let strategyGeneration = 0
let resumed: number | null = null

function isNotFound(err: unknown): boolean {
  return (err as { response?: { status?: number } })?.response?.status === 404
}

async function loadStrategy(): Promise<void> {
  const id = strategyId.value
  const generation = ++strategyGeneration
  if (id === null) {
    strategyState.value = "missing"
    return
  }
  if (strategyState.value !== "ready") strategyState.value = "loading"
  try {
    const row = await loadOne(id)
    if (generation !== strategyGeneration) return
    strategyState.value = "ready"
    strategyError.value = ""
    // A run requested elsewhere is followed here: the list page's handed-over stamp (`?req=`) only on
    // the first load of this id (a dismissed notice must not be revived by the old URL), a still
    // pending `run_requested_at` (e.g. requested in another tab) on every load.
    const stamp = resumed !== id ? parseStamp(route.query.req) : null
    resumed = id
    resumeRun(row, stamp)
  } catch (err) {
    if (generation !== strategyGeneration) return
    if (isNotFound(err)) strategyState.value = "missing"
    else if (strategyState.value === "ready") error.value = strategyErrorMessage(err, "刷新策略失败")
    else {
      strategyState.value = "failed"
      strategyError.value = strategyErrorMessage(err, "加载策略失败")
    }
  }
}

/** The first load, and the 重试 after a failed one. */
function start(): void {
  error.value = ""
  void loadStrategy()
  if (strategyId.value !== null && !meta.value) void loadMeta()
}

const pools = ref<StrategyPool[]>([])
const emailConfigs = ref<EmailConfig[]>([])
const existingCategories = ref<string[]>([])
const editing = shallowRef(false)
const editLoading = shallowRef(false)
const saving = shallowRef(false)
const formError = shallowRef("")

// Every id the route shows starts from scratch (the page is reused between detail routes).
watch(
  strategyId,
  () => {
    strategyState.value = "loading"
    strategyError.value = ""
    // The edit dialog and the handed-over request belonged to the previous strategy.
    editing.value = false
    formError.value = ""
    resumed = null
    start()
  },
  { immediate: true },
)

function loadPools(): void {
  listStrategyPools().then((list) => (pools.value = list), () => {})
}

/**
 * The form's sources are read when it opens (pools may have been edited on the 标的池 tab since), and
 * the form waits for them, so it never starts with an empty pool or email list. A failed source only
 * limits the form (no pool picker / email configs / category hints), as before.
 */
async function openEdit(): Promise<void> {
  if (editLoading.value) return
  const id = strategyId.value
  editLoading.value = true
  formError.value = ""
  try {
    const [m, p, e, list] = await Promise.allSettled([
      meta.value ? Promise.resolve(true) : loadMeta(),
      listStrategyPools(),
      listEmailConfigs(),
      listStrategies(),
    ])
    if (p.status === "fulfilled") pools.value = p.value
    if (e.status === "fulfilled") emailConfigs.value = e.value
    if (list.status === "fulfilled") existingCategories.value = distinctCategories(list.value)
    // The form needs the metadata (presets, defaults); `loadMeta` reported why it is missing.
    // …and only for the strategy it was opened on (the route may have moved meanwhile).
    if (m.status === "fulfilled" && meta.value && strategyId.value === id && strategy.value?.id === id) editing.value = true
  } finally {
    editLoading.value = false
  }
}

async function submit(definition: StrategyDefinition): Promise<void> {
  if (!strategy.value) return
  saving.value = true
  formError.value = ""
  try {
    await save(definition, strategy.value.id)
    editing.value = false
  } catch (err) {
    formError.value = strategyErrorMessage(err, "保存失败")
  } finally {
    saving.value = false
  }
}

/** 刷新: the strategy, the current tab's data, and the metadata if it never arrived. */
function reload(): void {
  error.value = ""
  void loadStrategy()
  void refresh()
  if (strategyId.value !== null && !meta.value) void loadMeta()
}

/** 重试 after the strategy failed to load: its history/runs may have failed with it. */
function retry(): void {
  start()
  void refresh()
}
</script>

<template>
  <div class="space-y-4">
    <router-link :to="{ name: 'admin-strategies' }" class="text-sm text-gray-500 no-underline hover:text-gray-800">← 策略列表</router-link>

    <p v-if="error && !missing" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>

    <p v-if="strategyState === 'loading'" class="text-sm text-gray-500">加载中…</p>
    <div v-else-if="strategyState === 'failed'" class="flex items-center gap-2">
      <p class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ strategyError }}</p>
      <button type="button" class="rounded border border-gray-300 px-3 py-1 text-xs text-gray-700" @click="retry">重试</button>
    </div>
    <section v-else-if="missing" class="rounded-lg border border-gray-200 px-4 py-6 text-sm text-gray-500">
      策略 #{{ route.params.id }} 不存在或已删除。
      <router-link :to="{ name: 'admin-strategies' }" class="ml-1 text-blue-600">返回策略列表</router-link>
    </section>

    <template v-else-if="strategy">
      <header class="space-y-2 rounded-lg border border-gray-200 p-4">
        <div class="flex flex-wrap items-center gap-3">
          <h2 class="text-lg font-medium text-gray-900">{{ strategy.name }}</h2>
          <span
            class="rounded px-2 py-0.5 text-xs"
            :class="strategy.enabled ? 'bg-green-100 text-green-700' : 'bg-gray-100 text-gray-500'"
          >
            {{ strategy.enabled ? "启用" : "停用" }}
          </span>
          <div class="ml-auto flex flex-wrap gap-1">
            <button
              type="button"
              class="rounded border border-blue-300 px-2 py-1 text-xs text-blue-600 disabled:opacity-50"
              :disabled="waiting"
              @click="requestRun(strategy)"
            >
              {{ waiting ? "等待中…" : "立即运行" }}
            </button>
            <button
              type="button"
              class="rounded border border-gray-300 px-2 py-1 text-xs text-gray-700 disabled:opacity-50"
              :disabled="editLoading"
              @click="openEdit"
            >
              {{ editLoading ? "加载中…" : "编辑" }}
            </button>
            <button type="button" class="rounded border border-gray-300 px-2 py-1 text-xs text-gray-700" @click="toggle(strategy)">
              {{ strategy.enabled ? "停用" : "启用" }}
            </button>
            <button type="button" class="rounded border border-gray-300 px-2 py-1 text-xs text-gray-700" @click="reload">刷新</button>
          </div>
        </div>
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
      </header>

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
        <router-link
          v-if="notice.phase === 'served' && activeTab !== 'runs'"
          :to="strategyDetailRoute(strategy.id, { tab: 'runs', run: notice.runId })"
          replace
          class="text-xs underline"
        >
          查看运行记录
        </router-link>
        <button type="button" class="ml-auto text-xs opacity-70 hover:opacity-100" @click="dismissRunNow(strategy.id)">关闭</button>
      </p>
      <div v-if="metaError && !meta" class="flex items-center gap-2 rounded bg-red-50 px-3 py-2 text-sm text-red-700">
        <span>{{ metaError }}（预设名称与评分设置暂不可用）</span>
        <button
          type="button"
          class="ml-auto rounded border border-red-300 px-2 py-0.5 text-xs disabled:opacity-50"
          :disabled="metaLoading"
          @click="loadMeta"
        >
          {{ metaLoading ? "加载中…" : "重试加载预设" }}
        </button>
      </div>
      <p v-if="poolWarning" class="rounded bg-amber-50 px-3 py-2 text-sm text-amber-800">{{ poolWarning }}</p>

      <nav class="flex flex-wrap items-end gap-1 border-b border-gray-200" aria-label="策略详情">
        <router-link
          v-for="tab in STRATEGY_TABS"
          :key="tab.key"
          :to="{ query: { ...route.query, tab: tab.key } }"
          replace
          :aria-current="activeTab === tab.key ? 'page' : undefined"
          :class="[
            '-mb-px border-b-2 px-4 py-2 text-sm no-underline transition-colors',
            activeTab === tab.key
              ? 'border-blue-600 font-medium text-blue-700'
              : 'border-transparent text-gray-600 hover:text-gray-900',
          ]"
        >
          {{ tab.label }}
        </router-link>
        <label v-if="activeTab === 'nav' || activeTab === 'scores'" class="mb-1.5 ml-auto flex items-center gap-1 text-xs text-gray-500">
          区间
          <select v-model="days" class="rounded border border-gray-300 px-2 py-1 text-xs">
            <option v-for="w in WINDOWS" :key="String(w.value)" :value="w.value">{{ w.label }}</option>
          </select>
        </label>
      </nav>

      <div v-if="activeTab !== 'runs'" class="space-y-4">
        <p v-if="replayError" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ replayError }}</p>
        <p v-else-if="replayLoading" class="text-sm text-gray-500">加载每日状态…</p>
        <p v-else-if="replayEmpty" class="rounded bg-blue-50 px-3 py-2 text-sm text-blue-800">
          尚无已保存的每日状态：首次运行会从起始日回放并保存每一天，之后每次运行只计算新的交易日。
          修改预设、标的池、费用、资金、起始日、成交价或信号时间会清空状态并在下次运行时重新回放。
        </p>

        <template v-if="replay">
          <StrategyNavPanel
            v-if="activeTab === 'nav'"
            v-model:calendar-tab="calendarTab"
            v-model:calendar-month="calendarMonth"
            :replay="replay"
            :base="navBase"
            :window-label="windowLabel"
          />
          <!-- Waits for the metadata (the preset's scorer settings), so it draws once, not twice; if
               the metadata failed it draws without them (the banner above offers a retry). -->
          <p v-else-if="activeTab === 'scores' && !meta && metaLoading" class="text-sm text-gray-500">加载预设信息…</p>
          <StrategyScoresPanel
            v-else-if="activeTab === 'scores'"
            v-model:selected-date="selectedDate"
            v-model:hidden="hiddenCodes"
            :replay="replay"
            :preset="preset"
          />
          <StrategyPositions v-else-if="activeTab === 'positions'" :view="replay" />
        </template>
      </div>

      <div v-if="runsMounted" v-show="activeTab === 'runs'">
        <p v-if="runsError" class="mb-2 rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ runsError }}</p>
        <StrategyRunTable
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
    </template>

    <StrategyFormDialog
      v-if="editing && meta && strategy"
      :meta="meta"
      :pools="pools"
      :email-configs="emailConfigs"
      :initial="strategy"
      :existing-categories="existingCategories"
      :saving="saving"
      :server-error="formError"
      @save="submit"
      @refresh-pools="loadPools"
      @close="editing = false"
    />
    <ChartOverlay />
  </div>
</template>
