<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from "vue"
import { onBeforeRouteUpdate, type RouteLocationRaw, useRoute, useRouter } from "vue-router"
import { type EmailConfig, listEmailConfigs } from "../api/emailConfigs"
import { type Strategy, type StrategyDefinition, strategyErrorMessage } from "../api/strategies"
import { type StrategyPool, listStrategyPools } from "../api/strategyPools"
import ChartOverlay from "../components/chart/ChartOverlay.vue"
import StrategyDetailModal from "../components/strategy/StrategyDetailModal.vue"
import StrategyFormDialog from "../components/strategy/StrategyFormDialog.vue"
import StrategyList from "../components/strategy/StrategyList.vue"
import StrategyPoolPanel from "../components/strategy/StrategyPoolPanel.vue"
import { type RunNowState, useStrategies } from "../composables/useStrategies"
import {
  type StrategySort,
  distinctCategories,
  emptyFilters,
  filterStrategies,
  sortStrategies,
} from "../utils/strategyFilter"
import { type StrategyTab, legacyStrategyRedirect, strategyDetailRoute } from "../utils/strategyRoutes"

// The 策略 list. A plain click on a strategy opens its detail in a full-screen dialog over the list
// (StrategyDetailModal, stepping through the list it was opened from); the links stay real links to
// the standalone detail page (admin-strategy-detail), so middle-click / Ctrl+click open that in a tab.
const {
  strategies,
  meta,
  loading,
  error,
  runNow,
  load,
  loadOne,
  refreshList,
  save,
  toggle,
  remove,
  requestRun,
  dismissRunNow,
} = useStrategies({
  // The list re-reads every strategy (the default `refreshServed`); the dialog, when it shows the
  // served strategy, highlights the run and reloads its history once: the `updated_at` watch has
  // already done so when the re-read moved it.
  onServed(id, runId, updatedAtChanged) {
    if (!detail.value || detailId.value !== id) return
    detailHighlight.value = runId
    if (!updatedAtChanged) void detailModal.value?.refresh()
  },
})

// The route's `beforeEnter` only sees entries: an in-page change to a legacy `?id=` URL is caught here.
onBeforeRouteUpdate(legacyStrategyRedirect)

const route = useRoute()
const router = useRouter()
const pools = ref<StrategyPool[]>([])
const poolsError = shallowRef("")
const emailConfigs = ref<EmailConfig[]>([])
const dialog = shallowRef<{ initial: Strategy | null } | null>(null)
const saving = shallowRef(false)
const formError = shallowRef("")
// Held here, not in the list, so the filters and the sort survive the 策略 ↔ 标的池 tab switch (not a reload).
const filters = ref(emptyFilters())
const sort = shallowRef<StrategySort>(null)
const existingCategories = computed(() => distinctCategories(strategies.value))

/** The detail dialog: the sequence it steps through (a snapshot taken when it opened), else closed. */
const detail = shallowRef<{ navIds: number[] } | null>(null)
const detailId = shallowRef(0)
const detailTab = shallowRef<StrategyTab>("positions")
const detailHighlight = shallowRef<number | null>(null)
const detailModal = ref<InstanceType<typeof StrategyDetailModal> | null>(null)
/** The dialog's own action errors (refresh, enable/disable): never the list's, nor another strategy's. */
const detailError = shallowRef("")
watch([detail, detailId], () => (detailError.value = ""))
/** The ids the list currently shows (its filters), in its (sorted) order. */
const visibleIds = computed(() =>
  meta.value
    ? sortStrategies(filterStrategies(strategies.value, filters.value, meta.value.presets), sort.value).map((s) => s.id)
    : [],
)

function openDetail(id: number, navIds: number[], options: { tab?: StrategyTab; runId?: number | null } = {}): void {
  detail.value = { navIds: navIds.includes(id) ? [...navIds] : [id] }
  detailId.value = id
  detailTab.value = options.tab ?? "positions"
  detailHighlight.value = options.runId ?? null
}

/** A run-now notice's 查看详情: its run history, stepping through the list as filtered (or all of it). */
function openNotice(notice: RunNowState): void {
  const ids = visibleIds.value.includes(notice.strategyId)
    ? visibleIds.value
    : sortStrategies(strategies.value, sort.value).map((s) => s.id)
  openDetail(notice.strategyId, ids, { tab: "runs", runId: notice.phase === "served" ? notice.runId : null })
}

async function reloadOne(id: number): Promise<void> {
  detailError.value = ""
  try {
    await loadOne(id)
  } catch (err) {
    if (detail.value && detailId.value === id) detailError.value = strategyErrorMessage(err, "刷新策略失败")
  }
}

function toggleInDetail(strategy: Strategy): void {
  void toggle(strategy, (message) => {
    if (!message || (detail.value && detailId.value === strategy.id)) detailError.value = message
  })
}

async function loadEmailConfigs(): Promise<void> {
  // Form source; a failure only limits the form (no email configs).
  const [e] = await Promise.allSettled([listEmailConfigs()])
  if (e.status === "fulfilled") emailConfigs.value = e.value
}

const TABS = [
  { key: "strategies", label: "策略" },
  { key: "pools", label: "标的池" },
] as const
const runNowNotices = computed(() => Object.values(runNow.value))
/** 策略 (default) or 标的池, kept in `?tab=` so the pool editor can link straight to it. */
const tab = computed(() => (route.query.tab === "pools" ? "pools" : "strategies"))

function setTab(next: "strategies" | "pools"): void {
  void router.replace({ query: { ...route.query, tab: next === "pools" ? "pools" : undefined } })
}

async function loadPools(): Promise<void> {
  try {
    pools.value = await listStrategyPools()
    poolsError.value = ""
  } catch (err) {
    poolsError.value = strategyErrorMessage(err, "加载标的池失败")
  }
}

/** Pool edits change strategies' pool names/sizes too. */
async function onPoolsChanged(): Promise<void> {
  await Promise.all([loadPools(), refreshList()])
}

/**
 * The detail page's run history for a notice: the served run, or the request's own stamp while it is
 * pending, so the detail page can still find the run if it is served before that page loads.
 */
function noticeLink(notice: RunNowState): RouteLocationRaw {
  return notice.phase === "served"
    ? strategyDetailRoute(notice.strategyId, { tab: "runs", run: notice.runId })
    : strategyDetailRoute(notice.strategyId, { tab: "runs", req: notice.requestedAt })
}

function strategyName(id: number): string {
  return strategies.value.find((s) => s.id === id)?.name ?? `#${id}`
}

function openCreate(): void {
  formError.value = ""
  dialog.value = { initial: null }
  void loadPools()
}

function openEdit(strategy: Strategy): void {
  formError.value = ""
  dialog.value = { initial: strategy }
  void loadPools()
  // From the detail dialog the page may have been open a while: re-read the form's sources.
  if (detail.value) void loadEmailConfigs()
}

async function submit(definition: StrategyDefinition): Promise<void> {
  saving.value = true
  formError.value = ""
  try {
    await save(definition, dialog.value?.initial?.id)
    dialog.value = null
    void loadPools()
  } catch (err) {
    formError.value = strategyErrorMessage(err, "保存失败")
  } finally {
    saving.value = false
  }
}

async function confirmDelete(strategy: Strategy): Promise<void> {
  if (!window.confirm(`删除策略「${strategy.name}」及其全部运行记录？告警记录会保留。`)) return
  await remove(strategy)
  void loadPools()
}

onMounted(async () => {
  await Promise.all([load(), loadPools()])
  await loadEmailConfigs()
})
</script>

<template>
  <div class="space-y-6">
    <header>
      <p class="text-sm text-gray-500">
        动量轮动策略：模拟盘持仓与订单由调度进程按计划计算并发送告警；“立即运行”在约 1 分钟内由调度进程执行（停用的策略也可手动运行）；单击策略名称或“详细结果”在当前页全屏查看策略的持仓、净值、评分与运行记录，可用 ‹ ›（← / →）切换上一个 / 下一个策略；按住 Ctrl / ⌘ 单击或中键单击则在新标签页打开独立详情页。
      </p>
    </header>

    <p v-if="error" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>
    <ul v-if="runNowNotices.length" class="space-y-1">
      <li
        v-for="notice in runNowNotices"
        :key="notice.strategyId"
        class="flex items-center gap-2 rounded px-3 py-2 text-sm"
        :class="{
          'bg-blue-50 text-blue-800': notice.phase === 'waiting',
          'bg-green-50 text-green-800': notice.phase === 'served',
          'bg-amber-50 text-amber-800': notice.phase === 'gave-up',
          'bg-red-50 text-red-700': notice.phase === 'failed',
        }"
      >
        <span class="font-medium">{{ strategyName(notice.strategyId) }}</span>
        <span>{{ notice.message }}</span>
        <router-link v-if="notice.phase !== 'failed'" v-slot="{ href }" :to="noticeLink(notice)" custom>
          <a :href="href" class="text-xs underline" @click.left.exact.prevent="openNotice(notice)">查看详情</a>
        </router-link>
        <button type="button" class="ml-auto text-xs opacity-70 hover:opacity-100" @click="dismissRunNow(notice.strategyId)">关闭</button>
      </li>
    </ul>

    <nav class="flex gap-1 border-b border-gray-200 text-sm">
      <button
        v-for="t in TABS"
        :key="t.key"
        type="button"
        class="-mb-px border-b-2 px-4 py-2"
        :class="tab === t.key ? 'border-blue-600 font-medium text-blue-700' : 'border-transparent text-gray-600 hover:text-gray-900'"
        @click="setTab(t.key)"
      >
        {{ t.label }}<span v-if="t.key === 'pools'" class="ml-1 text-xs text-gray-400">{{ pools.length }}</span>
      </button>
    </nav>

    <p v-if="poolsError" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ poolsError }}</p>
    <p v-if="loading" class="text-sm text-gray-500">加载中…</p>
    <template v-else-if="meta && tab === 'pools'">
      <StrategyPoolPanel
        :pools="pools"
        :presets="meta.presets"
        @changed="onPoolsChanged"
        @open="(id, navIds) => openDetail(id, navIds)"
      />
    </template>
    <template v-else-if="meta">
      <StrategyList
        v-model:filters="filters"
        v-model:sort="sort"
        :strategies="strategies"
        :presets="meta.presets"
        :preset-families="meta.preset_families"
        :pools="pools"
        :run-now="runNow"
        @create="openCreate"
        @open="(id, navIds) => openDetail(id, navIds)"
        @edit="openEdit"
        @run="requestRun"
        @toggle="toggle"
        @delete="confirmDelete"
      />
    </template>

    <StrategyFormDialog
      v-if="dialog && meta"
      :meta="meta"
      :pools="pools"
      :email-configs="emailConfigs"
      :initial="dialog.initial"
      :existing-categories="existingCategories"
      :saving="saving"
      :server-error="formError"
      @save="submit"
      @refresh-pools="loadPools"
      @close="dialog = null"
    />
    <StrategyDetailModal
      v-if="detail"
      ref="detailModal"
      v-model:id="detailId"
      v-model:tab="detailTab"
      v-model:highlight-run-id="detailHighlight"
      :strategies="strategies"
      :nav-ids="detail.navIds"
      :meta="meta"
      :error="detailError"
      :run-now="runNow"
      :blocked="!!(dialog && meta)"
      @close="detail = null"
      @run="requestRun"
      @edit="openEdit"
      @toggle="toggleInDetail"
      @reload="reloadOne"
      @dismiss-notice="dismissRunNow"
    />
    <!-- The one chart host of this page: CodeLinks in the detail dialog open it over the dialog. -->
    <ChartOverlay />
  </div>
</template>
