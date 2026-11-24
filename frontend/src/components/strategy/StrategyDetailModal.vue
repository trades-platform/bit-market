<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from "vue"
import type { Strategy, StrategyMeta } from "../../api/strategies"
import { useChartOverlay } from "../../composables/useChartOverlay"
import type { RunNowState } from "../../composables/useStrategies"
import { useStrategyReplay } from "../../composables/useStrategyReplay"
import type { StrategyTab } from "../../utils/strategyRoutes"
import StrategyDetailBody from "./StrategyDetailBody.vue"
import StrategyDetailHeader from "./StrategyDetailHeader.vue"

// A strategy's detail over the whole viewport (the 策略 list's own view of the standalone detail
// page), stepping through `navIds` with ‹ / › (← / A, → / D). It reads the list's state (strategies,
// metadata, run-now tracking) and emits every action, so opening it costs no `/strategies` or
// `/meta` request: only the shown tab's own data (see useStrategyReplay).
//
// `navIds` is the sequence it was opened with; only strategies deleted since are dropped, so one
// that stops matching the list's filters (disabled, re-categorised here) keeps its place.
const props = defineProps<{
  strategies: Strategy[]
  navIds: number[]
  meta: StrategyMeta | null
  /** The dialog's own action errors (the host clears them on open, close and a strategy switch). */
  error: string
  runNow: Record<number, RunNowState>
  /** A dialog of the host is open over this one (the edit form): keys belong to it. */
  blocked: boolean
}>()
const id = defineModel<number>("id", { required: true })
const tab = defineModel<StrategyTab>("tab", { required: true })
const highlightRunId = defineModel<number | null>("highlightRunId", { required: true })
const emit = defineEmits<{
  close: []
  run: [strategy: Strategy]
  edit: [strategy: Strategy]
  toggle: [strategy: Strategy]
  reload: [strategyId: number]
  dismissNotice: [strategyId: number]
}>()

const { target: chartTarget } = useChartOverlay()

const strategy = computed(() => props.strategies.find((s) => s.id === id.value) ?? null)
const notice = computed(() => props.runNow[id.value] ?? null)
const waiting = computed(() => notice.value?.phase === "waiting")
const sequence = computed(() => {
  const known = new Set(props.strategies.map((s) => s.id))
  // The shown one keeps its place even if it was just deleted, so the position stays readable.
  return props.navIds.filter((n) => n === id.value || known.has(n))
})
const index = computed(() => sequence.value.indexOf(id.value))
const hasPrev = computed(() => index.value > 0)
const hasNext = computed(() => index.value >= 0 && index.value < sequence.value.length - 1)

const days = shallowRef<number | null>(null)
const replayId = computed<number | null>(() => id.value)
const replay = useStrategyReplay(replayId, tab, days)

const scroller = ref<HTMLElement | null>(null)

/** Step to the previous/next strategy: tab, window and calendar granularity are kept. */
function step(delta: -1 | 1): void {
  const next = sequence.value[index.value + delta]
  if (next === undefined) return
  id.value = next
  highlightRunId.value = null
}

watch(id, () => void nextTick(() => scroller.value?.scrollTo({ top: 0 })))

// Text-free inputs keep ←/→ for navigation (as in KlineModal); text entry and selects capture them.
const NON_TEXT_INPUTS = new Set(["button", "submit", "reset", "image", "checkbox", "radio", "color", "file"])

function onKeydown(e: KeyboardEvent): void {
  // A layer above this one (the K-line chart and its constituents, the edit form) owns the keys:
  // one Escape closes only that layer, and arrows never switch the strategy behind it.
  if (props.blocked || chartTarget.value !== null) return
  if (e.repeat || e.isComposing || e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey) return
  if (e.key === "Escape") {
    emit("close")
    return
  }
  if (e.shiftKey) return
  const el = e.target as HTMLElement | null
  if (
    el &&
    (el.tagName === "TEXTAREA" ||
      el.tagName === "SELECT" ||
      el.isContentEditable ||
      (el.tagName === "INPUT" && !NON_TEXT_INPUTS.has((el as HTMLInputElement).type)))
  )
    return
  const isArrow = e.code === "ArrowLeft" || e.code === "ArrowRight"
  const delta = e.code === "ArrowLeft" || e.code === "KeyA" ? -1 : e.code === "ArrowRight" || e.code === "KeyD" ? 1 : 0
  if (delta === 0) return
  // Arrows never scroll a wide table sideways behind the dialog.
  if (isArrow) e.preventDefault()
  if (delta < 0 ? hasPrev.value : hasNext.value) step(delta)
}

let bodyOverflow = ""
onMounted(() => {
  bodyOverflow = document.body.style.overflow
  document.body.style.overflow = "hidden"
  window.addEventListener("keydown", onKeydown)
})
onBeforeUnmount(() => {
  window.removeEventListener("keydown", onKeydown)
  document.body.style.overflow = bodyOverflow
})

function onReload(): void {
  emit("reload", id.value)
  void replay.refresh()
}

function showRun(runId: number): void {
  tab.value = "runs"
  highlightRunId.value = runId
}

defineExpose({
  /** Reload the shown strategy's history and runs (a run-now request was served). */
  refresh: replay.refresh,
})
</script>

<template>
  <!-- z-[45]: above the app sidebar (z-40), below the edit form / K-line chart (z-50) and the
       constituents browser (z-60), which open over it. -->
  <div class="fixed inset-0 z-[45] flex flex-col bg-white" role="dialog" aria-modal="true" :aria-label="strategy?.name ?? '策略详情'">
    <header class="flex items-center gap-3 border-b border-gray-200 px-3 py-2 md:px-5 md:py-3">
      <StrategyDetailHeader
        v-if="strategy"
        :strategy="strategy"
        :waiting="waiting"
        @run="emit('run', strategy)"
        @edit="emit('edit', strategy)"
        @toggle="emit('toggle', strategy)"
        @reload="onReload"
      />
      <h2 v-else class="min-w-0 flex-1 truncate text-lg font-medium text-gray-500">策略 #{{ id }}</h2>

      <!-- Pinned to the far right at a fixed width, so ‹ and › stay put under the mouse whatever the
           name or the action buttons do. -->
      <div class="flex shrink-0 items-center gap-1">
        <button
          type="button"
          class="flex h-8 w-8 items-center justify-center rounded text-lg text-gray-500 enabled:hover:bg-gray-100 disabled:opacity-30"
          title="上一个策略 (← / A)"
          aria-label="上一个策略"
          :disabled="!hasPrev"
          @click="step(-1)"
        >‹</button>
        <span class="min-w-14 text-center text-xs tabular-nums text-gray-400">{{ index >= 0 ? index + 1 : "–" }} / {{ sequence.length }}</span>
        <button
          type="button"
          class="flex h-8 w-8 items-center justify-center rounded text-lg text-gray-500 enabled:hover:bg-gray-100 disabled:opacity-30"
          title="下一个策略 (→ / D)"
          aria-label="下一个策略"
          :disabled="!hasNext"
          @click="step(1)"
        >›</button>
        <button
          type="button"
          class="ml-1 flex h-8 w-8 items-center justify-center rounded text-gray-500 hover:bg-gray-100"
          title="关闭 (Esc)"
          aria-label="关闭"
          @click="emit('close')"
        >✕</button>
      </div>
    </header>

    <div ref="scroller" class="min-h-0 flex-1 overflow-y-auto p-3 md:p-5">
      <div class="space-y-4">
        <p v-if="error" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>
        <StrategyDetailBody
          v-if="strategy"
          v-model:tab="tab"
          v-model:days="days"
          :strategy="strategy"
          :meta="meta"
          :meta-loading="false"
          meta-error=""
          :notice="notice"
          :replay="replay"
          :highlight-run-id="highlightRunId"
          @show-run="showRun"
          @dismiss-notice="emit('dismissNotice', id)"
        />
        <p v-else class="rounded-lg border border-gray-200 px-4 py-6 text-sm text-gray-500">策略 #{{ id }} 不存在或已删除。</p>
      </div>
    </div>
  </div>
</template>
