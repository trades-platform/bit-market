<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from "vue"
import { useRoute, useRouter } from "vue-router"
import { type EmailConfig, listEmailConfigs } from "../api/emailConfigs"
import { type Group, listGroups } from "../api/groups"
import { type Strategy, type StrategyDefinition, strategyErrorMessage } from "../api/strategies"
import StrategyDetail from "../components/strategy/StrategyDetail.vue"
import StrategyFormDialog from "../components/strategy/StrategyFormDialog.vue"
import StrategyList from "../components/strategy/StrategyList.vue"
import { useStrategies } from "../composables/useStrategies"

const route = useRoute()
const router = useRouter()

const refreshKey = shallowRef(0)
const highlight = ref<{ strategyId: number; runId: number } | null>(null)
const { strategies, meta, loading, error, runNow, load, save, toggle, remove, requestRun, dismissRunNow } =
  useStrategies({
    onServed(strategyId, runId) {
      highlight.value = { strategyId, runId }
      refreshKey.value++
    },
  })

const groups = ref<Group[]>([])
const emailConfigs = ref<EmailConfig[]>([])
const dialog = shallowRef<{ initial: Strategy | null } | null>(null)
const saving = shallowRef(false)
const formError = shallowRef("")

/** The selected strategy lives in `?id=` so it can be linked to (e.g. from an alert). */
const selectedId = computed<number | null>(() => {
  const raw = Number(route.query.id)
  return Number.isInteger(raw) && raw > 0 ? raw : null
})
const selected = computed(() => strategies.value.find((s) => s.id === selectedId.value) ?? null)
const missingSelection = computed(() => selectedId.value !== null && !loading.value && meta.value && !selected.value)
const runNowNotices = computed(() => Object.values(runNow.value))
const highlightRunId = computed(() =>
  highlight.value && highlight.value.strategyId === selectedId.value ? highlight.value.runId : null,
)

function select(id: number | null): void {
  void router.replace({ query: { ...route.query, id: id === null ? undefined : String(id) } })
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
    const row = await save(definition, dialog.value?.initial?.id)
    dialog.value = null
    select(row.id)
  } catch (err) {
    formError.value = strategyErrorMessage(err, "保存失败")
  } finally {
    saving.value = false
  }
}

async function confirmDelete(strategy: Strategy): Promise<void> {
  if (!window.confirm(`删除策略「${strategy.name}」及其全部运行记录？告警记录会保留。`)) return
  if ((await remove(strategy)) && selectedId.value === strategy.id) select(null)
}

async function runStrategy(strategy: Strategy): Promise<void> {
  select(strategy.id)
  await requestRun(strategy)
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
        动量轮动策略：模拟盘持仓与订单由调度进程按计划计算并发送告警；“立即运行”在约 1 分钟内由调度进程执行（停用的策略也可手动运行）。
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
        <button type="button" class="ml-auto text-xs opacity-70 hover:opacity-100" @click="dismissRunNow(notice.strategyId)">关闭</button>
      </li>
    </ul>

    <p v-if="loading" class="text-sm text-gray-500">加载中…</p>
    <template v-else-if="meta">
      <StrategyList
        :strategies="strategies"
        :selected-id="selectedId"
        :presets="meta.presets"
        :run-now="runNow"
        @select="select"
        @create="openCreate"
        @edit="openEdit"
        @run="runStrategy"
        @toggle="toggle"
        @delete="confirmDelete"
      />
      <p v-if="missingSelection" class="text-sm text-gray-500">策略 #{{ selectedId }} 不存在或已删除。</p>
      <StrategyDetail
        v-if="selected"
        :key="selected.id"
        :strategy="selected"
        :meta="meta"
        :highlight-run-id="highlightRunId"
        :refresh-key="refreshKey"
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
