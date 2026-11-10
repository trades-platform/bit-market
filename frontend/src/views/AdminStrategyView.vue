<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from "vue"
import { onBeforeRouteUpdate, type RouteLocationRaw } from "vue-router"
import { type EmailConfig, listEmailConfigs } from "../api/emailConfigs"
import { type Group, listGroups } from "../api/groups"
import { type Strategy, type StrategyDefinition, strategyErrorMessage } from "../api/strategies"
import StrategyFormDialog from "../components/strategy/StrategyFormDialog.vue"
import StrategyList from "../components/strategy/StrategyList.vue"
import { type RunNowState, useStrategies } from "../composables/useStrategies"
import { legacyStrategyRedirect, strategyDetailRoute } from "../utils/strategyRoutes"

// The 策略 list; each strategy's detail is its own page (admin-strategy-detail), opened in a new tab.
const { strategies, meta, loading, error, runNow, load, save, toggle, remove, requestRun, dismissRunNow } =
  useStrategies()

// The route's `beforeEnter` only sees entries: an in-page change to a legacy `?id=` URL is caught here.
onBeforeRouteUpdate(legacyStrategyRedirect)

const groups = ref<Group[]>([])
const emailConfigs = ref<EmailConfig[]>([])
const dialog = shallowRef<{ initial: Strategy | null } | null>(null)
const saving = shallowRef(false)
const formError = shallowRef("")

const runNowNotices = computed(() => Object.values(runNow.value))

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
}

function openEdit(strategy: Strategy): void {
  formError.value = ""
  dialog.value = { initial: strategy }
}

async function submit(definition: StrategyDefinition): Promise<void> {
  saving.value = true
  formError.value = ""
  try {
    await save(definition, dialog.value?.initial?.id)
    dialog.value = null
  } catch (err) {
    formError.value = strategyErrorMessage(err, "保存失败")
  } finally {
    saving.value = false
  }
}

async function confirmDelete(strategy: Strategy): Promise<void> {
  if (!window.confirm(`删除策略「${strategy.name}」及其全部运行记录？告警记录会保留。`)) return
  await remove(strategy)
}

onMounted(async () => {
  await load()
  // Form sources; a failure only limits the form (no group picker / email configs).
  const [g, e] = await Promise.allSettled([listGroups(), listEmailConfigs()])
  if (g.status === "fulfilled") groups.value = g.value
  if (e.status === "fulfilled") emailConfigs.value = e.value
})
</script>

<template>
  <div class="space-y-6">
    <header>
      <p class="text-sm text-gray-500">
        动量轮动策略：模拟盘持仓与订单由调度进程按计划计算并发送告警；“立即运行”在约 1 分钟内由调度进程执行（停用的策略也可手动运行）；“详细结果”在新标签页打开策略的净值、评分与运行记录。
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
        <router-link
          v-if="notice.phase !== 'failed'"
          :to="noticeLink(notice)"
          target="_blank"
          class="text-xs underline"
        >
          查看详情
        </router-link>
        <button type="button" class="ml-auto text-xs opacity-70 hover:opacity-100" @click="dismissRunNow(notice.strategyId)">关闭</button>
      </li>
    </ul>

    <p v-if="loading" class="text-sm text-gray-500">加载中…</p>
    <template v-else-if="meta">
      <StrategyList
        :strategies="strategies"
        :presets="meta.presets"
        :run-now="runNow"
        @create="openCreate"
        @edit="openEdit"
        @run="requestRun"
        @toggle="toggle"
        @delete="confirmDelete"
      />
    </template>

    <StrategyFormDialog
      v-if="dialog && meta"
      :meta="meta"
      :groups="groups"
      :email-configs="emailConfigs"
      :initial="dialog.initial"
      :saving="saving"
      :server-error="formError"
      @save="submit"
      @close="dialog = null"
    />
  </div>
</template>
