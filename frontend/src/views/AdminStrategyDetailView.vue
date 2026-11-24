<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue"
import { useRoute, useRouter } from "vue-router"
import { type EmailConfig, listEmailConfigs } from "../api/emailConfigs"
import { type StrategyDefinition, listStrategies, strategyErrorMessage } from "../api/strategies"
import { type StrategyPool, listStrategyPools } from "../api/strategyPools"
import ChartOverlay from "../components/chart/ChartOverlay.vue"
import StrategyDetailBody from "../components/strategy/StrategyDetailBody.vue"
import StrategyDetailHeader from "../components/strategy/StrategyDetailHeader.vue"
import StrategyFormDialog from "../components/strategy/StrategyFormDialog.vue"
import { useStrategies } from "../composables/useStrategies"
import { useStrategyReplay } from "../composables/useStrategyReplay"
import { distinctCategories } from "../utils/strategyFilter"
import { type StrategyTab, parseId, parseStamp, parseStrategyTab, strategyDetailRoute } from "../utils/strategyRoutes"

// One strategy's standalone detail page (bookmarks, alert links, a list link opened in a new tab):
// the strategy's title row and actions, then the shared detail body (StrategyDetailBody, also shown
// by the 策略 list's full-screen dialog), its sub-tab kept in `?tab=`.
//
// Everything starts at once from the route's id: the strategy, the metadata and the current tab's
// data (see useStrategyReplay) — nothing waits for another response. The metadata only names the
// preset (and feeds the 评分 tab and the form), so it never holds the page back. The edit form's own
// sources (pools, email configs, other strategies' categories) are fetched when it is opened.
const route = useRoute()
const router = useRouter()
const strategyId = computed(() => parseId(route.params.id as string | string[] | undefined))
const activeTab = computed({
  get: () => parseStrategyTab(route.query.tab),
  set: (tab: StrategyTab) => void router.replace({ query: { ...route.query, tab } }),
})

const highlight = ref<{ strategyId: number; runId: number } | null>(null)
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
    if (id === strategyId.value) await loadStrategy()
  },
  onServed(id, runId, updatedAtChanged) {
    // Served for a strategy this page no longer shows (the route moved on while it was waited for).
    if (id !== strategyId.value) return
    highlight.value = { strategyId: id, runId }
    // The re-read moved `updated_at`: the body's watch reloaded the history already (exactly once).
    if (!updatedAtChanged) void refresh()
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
const notice = computed(() => (strategy.value ? runNow.value[strategy.value.id] ?? null : null))
const waiting = computed(() => notice.value?.phase === "waiting")
/** The run served by a run-now request here, else the one named by `?run=` (the list page's link). */
const highlightRunId = computed(() =>
  highlight.value && highlight.value.strategyId === strategyId.value ? highlight.value.runId : parseId(route.query.run),
)

// Page-level, so switching tabs keeps the window.
const days = shallowRef<number | null>(null)

// Not gated on the strategy: its history and runs start together with it. While it is missing or
// failed the body is not rendered, so their own 404/errors are never shown.
const replayId = computed(() => strategyId.value)
const replay = useStrategyReplay(replayId, activeTab, days)
const { refresh } = replay

watch(replayId, () => (highlight.value = null))

/** 查看运行记录 on a served notice: the runs tab, highlighting that run. */
function showRun(runId: number): void {
  if (strategy.value) void router.replace(strategyDetailRoute(strategy.value.id, { tab: "runs", run: runId }))
}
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
      <header class="flex rounded-lg border border-gray-200 p-4">
        <StrategyDetailHeader
          :strategy="strategy"
          :waiting="waiting"
          :edit-loading="editLoading"
          @run="requestRun(strategy)"
          @edit="openEdit"
          @toggle="toggle(strategy)"
          @reload="reload"
        />
      </header>
      <StrategyDetailBody
        v-model:tab="activeTab"
        v-model:days="days"
        :strategy="strategy"
        :meta="meta"
        :meta-loading="metaLoading"
        :meta-error="metaError"
        :notice="notice"
        :replay="replay"
        :highlight-run-id="highlightRunId"
        @show-run="showRun"
        @dismiss-notice="dismissRunNow(strategy.id)"
        @retry-meta="loadMeta"
      />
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
