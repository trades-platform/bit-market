<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue"
import { AxiosError } from "axios"
import {
  type MaProximityItem,
  type MaProximityTimeframe,
  type MaProximityTarget,
  type MaProximitySide,
  listMaProximityStates,
} from "../../api/maProximityStates"
import type { InstrumentType } from "../../api/instruments"
import {
  batchAddInstrumentsToGroup,
  createGroup,
  listGroups,
  type Group,
  type GroupBatchAssignResponse,
} from "../../api/groups"
import KlineModal from "../../components/chart/KlineModal.vue"
import KlineGridModal from "../../components/chart/KlineGridModal.vue"
import { futuresMarket } from "../../utils/futures"
import { useVirtualRows } from "../../composables/useVirtualRows"

/**
 * Resolve the K-line routing domain for a row. Futures must be pinned to their
 * nanhua ``cn_future_*`` domain (the bare ``futures`` type is not a valid market
 * and the chart endpoint rejects it); every other type uses default routing, so
 * an empty string omits the ``market`` param entirely.
 */
function marketFor(item: MaProximityItem): string {
  return item.type === "futures" ? futuresMarket(item.code) : ""
}

const TYPE_OPTIONS: { value: InstrumentType; label: string }[] = [
  { value: "etf", label: "ETF" },
  { value: "cn_stock", label: "A 股" },
  { value: "hk_stock", label: "港股" },
  { value: "us_stock", label: "美股" },
  { value: "futures", label: "期货" },
]

const TIMEFRAMES: { value: MaProximityTimeframe; label: string }[] = [
  { value: "2h", label: "2小时" },
  { value: "1d", label: "日线" },
  { value: "1w", label: "周线" },
  { value: "1M", label: "月线" },
]

const TARGETS: { value: MaProximityTarget; label: string }[] = [
  { value: "ma20", label: "MA20" },
  { value: "ma60", label: "MA60" },
]

const SIDES: { value: MaProximitySide; label: string }[] = [
  { value: "any", label: "不限" },
  { value: "above", label: "均线上方" },
  { value: "below", label: "均线下方" },
]

const type = ref<InstrumentType>("cn_stock")
const timeframe = ref<MaProximityTimeframe>("1d")
const target = ref<MaProximityTarget>("ma20")
const side = ref<MaProximitySide>("any")
const order = ref<"asc" | "desc">("asc")
const band = ref<number | null>(null)
const minConv = ref<number | null>(null)
const minAngle = ref<number | null>(null)
const maxAngle = ref<number | null>(null)

const loading = ref(false)
const error = ref("")
const items = ref<MaProximityItem[]>([])
const asOf = ref<string | null>(null)
// One fetch per (type, timeframe), cached client-side; target/band/side/angle/
// order are applied client-side, so only a type/timeframe change hits the network.
const cache = ref<Record<string, MaProximityItem[]>>({})

const groups = ref<Group[]>([])
const groupLoadError = ref("")
const selectedGroupId = ref<number | null>(null)
const batchAssignDialogOpen = ref(false)
const batchAssignConfirmOpen = ref(false)
const batchAssignLoading = ref(false)
const batchAssignError = ref("")
const batchAssignResult = ref<GroupBatchAssignResponse | null>(null)
const newGroupName = ref("")
const creatingGroup = ref(false)
const selectedListExpanded = ref(false)
const confirmListExpanded = ref(false)
const failedListExpanded = ref(false)
const previewItemLimit = ref(20)
let resizeRaf = 0

function updatePreviewItemLimit(): void {
  previewItemLimit.value = window.innerWidth < 640 ? 8 : 20
}

function onResize(): void {
  if (resizeRaf) return
  resizeRaf = requestAnimationFrame(() => {
    resizeRaf = 0
    updatePreviewItemLimit()
    measureViewport()
  })
}

// Multi-select for batch chart viewing.
const selectedKeys = ref<Set<string>>(new Set())

// Client-side view over the loaded (type, timeframe): apply side/band/conv/angle
// filters and order by |dist|, mirroring the old server behaviour. The target
// (ma20/ma60) selects which columns the filters read. No network on change.
const displayItems = computed<MaProximityItem[]>(() => {
  let rows = items.value
  if (side.value === "above") rows = rows.filter((r) => { const d = distValue(r); return d !== null && d > 0 })
  else if (side.value === "below") rows = rows.filter((r) => { const d = distValue(r); return d !== null && d < 0 })
  if (band.value !== null) {
    const b = band.value
    rows = rows.filter((r) => { const d = distValue(r); return d !== null && Math.abs(d) <= b })
  }
  if (minConv.value !== null) {
    const c = minConv.value
    rows = rows.filter((r) => convValue(r) >= c)
  }
  if (minAngle.value !== null) {
    const a = minAngle.value
    rows = rows.filter((r) => { const g = angleValue(r); return g !== null && g >= a })
  }
  if (maxAngle.value !== null) {
    const a = maxAngle.value
    rows = rows.filter((r) => { const g = angleValue(r); return g !== null && g <= a })
  }
  const asc = order.value === "asc"
  return [...rows].sort((x, y) => {
    const dx = distValue(x)
    const dy = distValue(y)
    const nx = dx === null || dx === undefined
    const ny = dy === null || dy === undefined
    if (nx && ny) return 0
    if (nx) return 1 // nulls last
    if (ny) return -1
    return asc ? Math.abs(dx!) - Math.abs(dy!) : Math.abs(dy!) - Math.abs(dx!)
  })
})

// Virtualized rendering: only the rows in the viewport are mounted. ROW_HEIGHT
// must be >= the natural row content height (a ``tr`` height is a minimum), so it
// pins every row exactly and keeps the windowing math drift-free.
const ROW_HEIGHT = 56
const scrollBox = ref<HTMLElement | null>(null)
const scrollTop = ref(0)
const viewportHeight = ref(600)
// Max height of the scroll box: fill from its top down to near the viewport
// bottom so the page below isn't left blank. Recomputed on mount/resize/reload.
const boxMaxHeight = ref(600)
const { visible: visibleRows, padTop, padBottom } = useVirtualRows(
  displayItems,
  scrollTop,
  viewportHeight,
  ROW_HEIGHT,
)
function onTableScroll(e: Event): void {
  scrollTop.value = (e.target as HTMLElement).scrollTop
}
function measureViewport(): void {
  const el = scrollBox.value
  const top = el ? el.getBoundingClientRect().top : 160
  // Fill down to the bottom of the scrollable <main> (its height is the visible
  // app height, see utils/appHeight.ts), less a margin for its bottom padding,
  // so the page below the table isn't left blank. visualViewport matches the
  // truly-visible height on mobile WebViews where innerHeight overcounts.
  const appHeight = window.visualViewport?.height ?? window.innerHeight
  boxMaxHeight.value = Math.max(280, Math.round(appHeight - top - 24))
  viewportHeight.value = boxMaxHeight.value
}

const selectedItems = computed(() => displayItems.value.filter(isSelected))

// Batch chart viewer: a list of items paged through one full-screen chart.
const batch = ref<{ list: MaProximityItem[]; index: number } | null>(null)
const current = computed(() => (batch.value ? batch.value.list[batch.value.index] : null))

const activeGroups = computed(() => groups.value.filter((group) => group.type === type.value))
const selectedGroup = computed(
  () => activeGroups.value.find((group) => group.id === selectedGroupId.value) ?? null,
)

const failedBatchItems = computed(() => batchAssignResult.value?.items.filter((item) => item.status === "failed") ?? [])
const hasSelectedOverflow = computed(() => selectedItems.value.length > previewItemLimit.value)
const selectedPreviewItems = computed(() =>
  selectedListExpanded.value || !hasSelectedOverflow.value
    ? selectedItems.value
    : selectedItems.value.slice(0, previewItemLimit.value),
)
const confirmPreviewItems = computed(() =>
  confirmListExpanded.value || !hasSelectedOverflow.value
    ? selectedItems.value
    : selectedItems.value.slice(0, previewItemLimit.value),
)
const hasFailedOverflow = computed(() => failedBatchItems.value.length > previewItemLimit.value)
const failedPreviewItems = computed(() =>
  failedListExpanded.value || !hasFailedOverflow.value
    ? failedBatchItems.value
    : failedBatchItems.value.slice(0, previewItemLimit.value),
)

// Image wall (grid of mini charts). Shows checked items, or all when none checked.
const showWall = ref(false)
const wallItems = computed(() =>
  (selectedKeys.value.size > 0 ? displayItems.value.filter(isSelected) : displayItems.value).map((item) => ({
    code: item.code,
    name: item.name,
    market: marketFor(item),
  })),
)

/** Pick the field for the currently selected MA target. */
function maValue(item: MaProximityItem): number | null {
  return target.value === "ma20" ? item.ma20 : item.ma60
}
function distValue(item: MaProximityItem): number | null {
  return target.value === "ma20" ? item.dist_ma20 : item.dist_ma60
}
function convValue(item: MaProximityItem): number {
  return target.value === "ma20" ? item.conv_ma20 : item.conv_ma60
}
function angleValue(item: MaProximityItem): number | null {
  return target.value === "ma20" ? item.ma20_angle : item.ma60_angle
}

/** Tailwind text color for a signed value: positive red, negative green. */
function numColor(v: number | null): string {
  if (v === null || v === undefined) return "text-gray-400"
  if (v > 0) return "text-red-600"
  if (v < 0) return "text-green-600"
  return "text-gray-400"
}

function typeLabelOf(value: InstrumentType): string {
  return TYPE_OPTIONS.find((option) => option.value === value)?.label ?? value
}

function fmt(v: number | null, digits = 2): string {
  if (v === null || v === undefined) return "—"
  return v.toFixed(digits)
}

function distText(v: number | null): string {
  if (v === null || v === undefined) return "—"
  const sign = v > 0 ? "+" : ""
  return `${sign}${v.toFixed(2)}%`
}

const formattedAsOf = computed(() => {
  if (!asOf.value) return ""
  return new Date(asOf.value).toLocaleDateString()
})

async function load(): Promise<void> {
  const key = `${type.value}:${timeframe.value}`
  const cached = cache.value[key]
  if (cached) {
    items.value = cached
    asOf.value = cached.length > 0 ? cached[0].as_of : null
    selectedKeys.value = new Set()
    return
  }
  loading.value = true
  error.value = ""
  try {
    const resp = await listMaProximityStates({ type: type.value, timeframe: timeframe.value })
    cache.value = { ...cache.value, [key]: resp.results }
    items.value = resp.results
    asOf.value = resp.results.length > 0 ? resp.results[0].as_of : null
    selectedKeys.value = new Set()
  } catch (err) {
    error.value =
      err instanceof AxiosError
        ? (err.response?.data?.detail ?? "加载 MA 靠近数据失败")
        : "加载 MA 靠近数据失败"
    items.value = []
  } finally {
    loading.value = false
  }
}

async function loadGroups(): Promise<void> {
  groupLoadError.value = ""
  try {
    const list = await listGroups(type.value)
    groups.value = list
    if (selectedGroupId.value === null || !list.some((group) => group.id === selectedGroupId.value)) {
      selectedGroupId.value = list[0]?.id ?? null
    }
  } catch {
    groupLoadError.value = "加载分组失败"
    groups.value = []
    selectedGroupId.value = null
  }
}

function resetFilters(): void {
  type.value = "cn_stock"
  target.value = "ma20"
  timeframe.value = "1d"
  side.value = "any"
  order.value = "asc"
  band.value = null
  minConv.value = null
  minAngle.value = null
  maxAngle.value = null
  void load()
}

watch(type, async () => {
  await loadGroups()
  await load()
})

// Timeframe selects which stored rows exist, so it triggers a (cached) reload;
// target/band/side/angle/order are client-side only.
watch(timeframe, () => {
  void load()
})

// Re-measure the scroll viewport once data appears and reset scroll to the top.
watch(
  () => displayItems.value.length,
  (n, prev) => {
    if (n > 0 && (prev ?? 0) === 0) void nextTick(measureViewport)
    if (scrollBox.value) scrollBox.value.scrollTop = 0
    scrollTop.value = 0
  },
)

// Banners above the table (errors / batch-assign result) shift its top, so
// re-measure the fill height when they toggle to keep it flush with the page.
watch([error, groupLoadError, batchAssignResult], () => void nextTick(measureViewport))

function keyOf(item: MaProximityItem): string {
  return `${item.type}-${item.code}`
}

function isSelected(item: MaProximityItem): boolean {
  return selectedKeys.value.has(keyOf(item))
}

function toggleSelect(item: MaProximityItem): void {
  const next = new Set(selectedKeys.value)
  const k = keyOf(item)
  if (next.has(k)) next.delete(k)
  else next.add(k)
  selectedKeys.value = next
}

const allSelected = computed(
  () => displayItems.value.length > 0 && selectedKeys.value.size === displayItems.value.length,
)

function toggleSelectAll(): void {
  selectedKeys.value = allSelected.value
    ? new Set()
    : new Set(displayItems.value.map(keyOf))
}

function openBatchAssignDialog(): void {
  if (selectedItems.value.length === 0) return
  batchAssignError.value = ""
  batchAssignConfirmOpen.value = false
  batchAssignDialogOpen.value = true
  batchAssignResult.value = null
  selectedListExpanded.value = false
  confirmListExpanded.value = false
}

function closeBatchAssignDialog(): void {
  batchAssignDialogOpen.value = false
  batchAssignConfirmOpen.value = false
  batchAssignError.value = ""
  selectedListExpanded.value = false
  confirmListExpanded.value = false
}

function openBatchAssignConfirm(): void {
  if (!selectedGroup.value || selectedItems.value.length === 0) {
    batchAssignError.value = "请选择分组并至少勾选一条标的。"
    return
  }
  batchAssignError.value = ""
  batchAssignConfirmOpen.value = true
  confirmListExpanded.value = false
}

function closeBatchAssignConfirm(): void {
  batchAssignConfirmOpen.value = false
  confirmListExpanded.value = false
}

async function handleCreateBatchGroup(): Promise<void> {
  const name = newGroupName.value.trim()
  if (!name) {
    batchAssignError.value = "请输入分组名称。"
    return
  }
  creatingGroup.value = true
  batchAssignError.value = ""
  try {
    const created = await createGroup(name, type.value)
    groups.value = [...groups.value, created]
    selectedGroupId.value = created.id
    newGroupName.value = ""
  } catch (err) {
    batchAssignError.value =
      err instanceof AxiosError
        ? (err.response?.data?.detail ?? "创建分组失败")
        : "创建分组失败"
  } finally {
    creatingGroup.value = false
  }
}

async function submitBatchAssign(): Promise<void> {
  if (!selectedGroup.value || selectedItems.value.length === 0) return
  batchAssignLoading.value = true
  batchAssignError.value = ""
  try {
    batchAssignResult.value = await batchAddInstrumentsToGroup(selectedGroup.value.id, {
      instrument_type: type.value,
      items: selectedItems.value.map((item) => ({ code: item.code, name: item.name })),
    })
    selectedKeys.value = new Set()
    batchAssignConfirmOpen.value = false
    batchAssignDialogOpen.value = false
    selectedListExpanded.value = false
    confirmListExpanded.value = false
    failedListExpanded.value = false
  } catch (err) {
    batchAssignError.value =
      err instanceof AxiosError
        ? (err.response?.data?.detail ?? "批量加入分组失败")
        : "批量加入分组失败"
  } finally {
    batchAssignLoading.value = false
  }
}

/** Open the viewer starting at the given item.
 *  Uses checked items if any, otherwise all items in table order. */
function openKline(item: MaProximityItem): void {
  const list = selectedKeys.value.size > 0 ? displayItems.value.filter(isSelected) : displayItems.value
  const index = list.indexOf(item)
  batch.value = { list, index: Math.max(0, index) }
}

function batchPrev(): void {
  if (batch.value && batch.value.index > 0) batch.value.index -= 1
}

function batchNext(): void {
  if (batch.value && batch.value.index < batch.value.list.length - 1) batch.value.index += 1
}

onMounted(() => {
  updatePreviewItemLimit()
  window.addEventListener("resize", onResize)
  void loadGroups()
  void load()
  void nextTick(measureViewport)
})

onBeforeUnmount(() => {
  window.removeEventListener("resize", onResize)
  if (resizeRaf) cancelAnimationFrame(resizeRaf)
})
</script>

<template>
  <div>
    <p v-if="error" class="mb-4 rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>

    <div v-if="formattedAsOf" class="mb-2 text-xs text-gray-400">数据截至 {{ formattedAsOf }}</div>

    <!-- Filters -->
    <section class="mb-4 flex flex-wrap items-end gap-3">
      <label class="block text-sm">
        <span class="text-gray-700">类型</span>
        <select
          v-model="type"
          class="mt-1 block w-32 rounded border border-gray-300 px-3 py-2 text-sm"
        >
          <option v-for="o in TYPE_OPTIONS" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </label>
      <label class="block text-sm">
        <span class="text-gray-700">周期</span>
        <select
          v-model="timeframe"
          class="mt-1 block w-28 rounded border border-gray-300 px-3 py-2 text-sm"
        >
          <option v-for="t in TIMEFRAMES" :key="t.value" :value="t.value">{{ t.label }}</option>
        </select>
      </label>
      <label class="block text-sm">
        <span class="text-gray-700">均线</span>
        <select
          v-model="target"
          class="mt-1 block w-28 rounded border border-gray-300 px-3 py-2 text-sm"
        >
          <option v-for="t in TARGETS" :key="t.value" :value="t.value">{{ t.label }}</option>
        </select>
      </label>
      <label class="block text-sm">
        <span class="text-gray-700">位置</span>
        <select
          v-model="side"
          class="mt-1 block w-32 rounded border border-gray-300 px-3 py-2 text-sm"
        >
          <option v-for="s in SIDES" :key="s.value" :value="s.value">{{ s.label }}</option>
        </select>
      </label>
      <label class="block text-sm">
        <span class="text-gray-700">排序</span>
        <select
          v-model="order"
          class="mt-1 block w-32 rounded border border-gray-300 px-3 py-2 text-sm"
        >
          <option value="asc">偏离最小优先</option>
          <option value="desc">偏离最大优先</option>
        </select>
      </label>
      <label class="block text-sm">
        <span class="text-gray-700">偏离度 ≤</span>
        <input
          v-model.number="band"
          type="number"
          step="0.1"
          placeholder="不限(%)"
          class="mt-1 block w-24 rounded border border-gray-300 px-3 py-2 text-sm"
        />
      </label>
      <label class="block text-sm">
        <span class="text-gray-700">收敛 ≥</span>
        <input
          v-model.number="minConv"
          type="number"
          placeholder="不限(bar)"
          class="mt-1 block w-24 rounded border border-gray-300 px-3 py-2 text-sm"
        />
      </label>
      <label class="block text-sm">
        <span class="text-gray-700">角度 ≥</span>
        <input
          v-model.number="minAngle"
          type="number"
          step="0.1"
          placeholder="不限(°)"
          class="mt-1 block w-24 rounded border border-gray-300 px-3 py-2 text-sm"
        />
      </label>
      <label class="block text-sm">
        <span class="text-gray-700">角度 ≤</span>
        <input
          v-model.number="maxAngle"
          type="number"
          step="0.1"
          placeholder="不限(°)"
          class="mt-1 block w-24 rounded border border-gray-300 px-3 py-2 text-sm"
        />
      </label>
      <button
        type="button"
        class="rounded border border-gray-300 px-3 py-2 text-sm text-gray-700 hover:bg-gray-50"
        @click="resetFilters"
      >
        重置
      </button>
      <button
        type="button"
        class="rounded border border-blue-600 px-3 py-2 text-sm font-medium text-blue-600 enabled:hover:bg-blue-50 disabled:opacity-40"
        :disabled="displayItems.length === 0"
        @click="showWall = true"
      >
        图片墙{{ selectedKeys.size > 0 ? `（${selectedKeys.size}）` : "" }}
      </button>
      <button
        type="button"
        class="rounded border border-emerald-600 px-3 py-2 text-sm font-medium text-emerald-700 enabled:hover:bg-emerald-50 disabled:opacity-40"
        :disabled="selectedItems.length === 0"
        @click="openBatchAssignDialog"
      >
        批量入组（{{ selectedItems.length }}）
      </button>
      <span class="ml-auto text-xs text-gray-400">共 {{ displayItems.length }} 条</span>
    </section>

    <p v-if="groupLoadError" class="mb-4 rounded bg-amber-50 px-3 py-2 text-sm text-amber-700">
      {{ groupLoadError }}
    </p>

    <section v-if="batchAssignResult" class="mb-4 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
      <div class="flex flex-wrap items-center gap-2">
        <strong>批量入组完成</strong>
        <span>目标分组：{{ batchAssignResult.group.name }}</span>
        <span>总计 {{ batchAssignResult.summary.total }} 条</span>
        <span>新增并加入 {{ batchAssignResult.summary.created_linked }} 条</span>
        <span>已加入 {{ batchAssignResult.summary.linked }} 条</span>
        <span>已存在 {{ batchAssignResult.summary.already_linked }} 条</span>
        <span v-if="batchAssignResult.summary.failed">失败 {{ batchAssignResult.summary.failed }} 条</span>
      </div>
      <div v-if="failedBatchItems.length" class="mt-2 text-xs text-emerald-700">
        失败项：
        <span v-for="item in failedPreviewItems" :key="item.code" class="mr-2 inline-block rounded bg-white/80 px-2 py-1">
          {{ item.code }}
        </span>
        <button
          v-if="hasFailedOverflow"
          type="button"
          class="inline-flex rounded border border-emerald-300 bg-white px-2 py-1 text-[11px] font-medium text-emerald-700 hover:bg-emerald-100"
          @click="failedListExpanded = !failedListExpanded"
        >
          {{ failedListExpanded ? "收起" : `展开全部（${failedBatchItems.length}）` }}
        </button>
      </div>
    </section>

    <!-- Table -->
    <p v-if="loading" class="text-sm text-gray-500">加载中…</p>
    <p v-else-if="items.length === 0" class="text-sm text-gray-500">
      暂无数据。请确认 ma_proximity_scan 任务已运行。
    </p>
    <div
      v-else
      ref="scrollBox"
      class="overflow-auto rounded-lg border border-gray-200"
      :style="{ maxHeight: boxMaxHeight + 'px' }"
      @scroll="onTableScroll"
    >
      <table class="w-full text-left text-sm">
        <thead class="sticky top-0 z-10 bg-gray-50 text-xs text-gray-500">
          <tr>
            <th class="w-10 px-3 py-2 text-center">
              <input
                type="checkbox"
                class="cursor-pointer"
                :checked="allSelected"
                title="全选 / 取消全选"
                @change="toggleSelectAll"
              />
            </th>
            <th class="px-3 py-2">名称 / 代码</th>
            <th class="px-3 py-2 text-right">收盘价</th>
            <th class="px-3 py-2 text-right">{{ target === "ma20" ? "MA20" : "MA60" }}</th>
            <th
              class="px-3 py-2 text-right"
              title="(收盘价 − 均线) / 均线 × 100%，正=均线上方、负=均线下方"
            >
              偏离度<span class="ml-0.5 text-gray-400">ⓘ</span>
            </th>
            <th
              class="px-3 py-2 text-right"
              title="连续向均线靠拢的 bar 数（|偏离度|逐根递减，0=最新一根未在靠近）"
            >
              收敛<span class="ml-0.5 text-gray-400">ⓘ</span>
            </th>
            <th
              class="px-3 py-2 text-right"
              title="均线的 ATR 归一化倾角(度)，正=上行、负=下行"
            >
              {{ target === "ma20" ? "MA20 角度" : "MA60 角度" }}<span class="ml-0.5 text-gray-400">ⓘ</span>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="padTop > 0" :style="{ height: padTop + 'px' }">
            <td colspan="7"></td>
          </tr>
          <tr
            v-for="item in visibleRows"
            :key="`${item.type}-${item.code}`"
            class="cursor-pointer border-t border-gray-100 hover:bg-gray-50"
            :class="isSelected(item) ? 'bg-blue-50/40' : ''"
            :style="{ height: ROW_HEIGHT + 'px' }"
            @click="openKline(item)"
          >
            <td class="w-10 px-3 py-2 text-center" @click.stop>
              <input
                type="checkbox"
                class="cursor-pointer"
                :checked="isSelected(item)"
                @change="toggleSelect(item)"
              />
            </td>
            <td class="px-3 py-2">
              <div class="font-medium text-gray-900">{{ item.name }}</div>
              <div class="text-xs text-gray-400">{{ item.code }}</div>
            </td>
            <td class="px-3 py-2 text-right font-mono text-gray-700">{{ fmt(item.close) }}</td>
            <td class="px-3 py-2 text-right font-mono text-gray-700">{{ fmt(maValue(item)) }}</td>
            <td class="px-3 py-2 text-right font-mono" :class="numColor(distValue(item))">
              {{ distText(distValue(item)) }}
            </td>
            <td class="px-3 py-2 text-right font-mono text-gray-700">{{ convValue(item) }}</td>
            <td class="px-3 py-2 text-right font-mono" :class="numColor(angleValue(item))">
              {{ fmt(angleValue(item)) }}°
            </td>
          </tr>
          <tr v-if="padBottom > 0" :style="{ height: padBottom + 'px' }">
            <td colspan="7"></td>
          </tr>
        </tbody>
      </table>
    </div>

    <KlineModal
      v-if="current && batch"
      :key="`${current.type}-${current.code}`"
      :symbol="current.code"
      :name="current.name"
      :market="marketFor(current)"
      :type="current.type"
      :position="batch.list.length > 1 ? `${batch.index + 1} / ${batch.list.length}` : ''"
      :has-prev="batch.index > 0"
      :has-next="batch.index < batch.list.length - 1"
      @close="batch = null"
      @prev="batchPrev"
      @next="batchNext"
    />

    <!-- Image wall (grid of mini charts) -->
    <KlineGridModal
      v-if="showWall"
      title="MA 靠近图片墙"
      :items="wallItems"
      :type="type"
      @close="showWall = false"
    />

    <!-- Batch assign dialog -->
    <div
      v-if="batchAssignDialogOpen"
      class="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/40 p-4 sm:items-center"
      @click.self="closeBatchAssignDialog"
    >
      <div class="w-full max-w-3xl rounded-xl bg-white shadow-xl">
        <header class="flex items-center justify-between border-b border-gray-100 px-5 py-3">
          <h2 class="text-base font-semibold text-gray-900">{{ typeLabelOf(type) }}批量入组</h2>
          <button
            type="button"
            class="rounded-md p-1 text-gray-400 hover:bg-gray-100 hover:text-gray-600"
            @click="closeBatchAssignDialog"
          >
            <svg class="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
            </svg>
          </button>
        </header>

        <div class="max-h-[70vh] space-y-5 overflow-y-auto px-5 py-4">
          <section class="rounded-lg border border-gray-200 bg-gray-50 p-3">
            <div class="flex items-center justify-between gap-2">
              <div>
                <div class="text-xs font-medium text-gray-500">已选择标的</div>
                <div class="mt-1 text-sm text-gray-700">{{ selectedItems.length }} 条</div>
              </div>
            </div>
            <div class="mt-3 flex flex-wrap gap-2">
              <span
                v-for="item in selectedPreviewItems"
                :key="`${item.type}-${item.code}`"
                class="inline-flex items-center gap-1 rounded-full bg-white px-2.5 py-1 text-xs text-gray-700 ring-1 ring-gray-200"
              >
                <span class="font-medium text-gray-900">{{ item.name }}</span>
                <span class="font-mono text-gray-400">{{ item.code }}</span>
              </span>
              <button
                v-if="hasSelectedOverflow"
                type="button"
                class="inline-flex items-center rounded-full border border-gray-300 bg-white px-2.5 py-1 text-xs font-medium text-gray-600 hover:bg-gray-100"
                @click="selectedListExpanded = !selectedListExpanded"
              >
                {{ selectedListExpanded ? "收起" : `展开全部（${selectedItems.length}）` }}
              </button>
            </div>
          </section>

          <section>
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h3 class="text-sm font-semibold text-gray-700">目标分组</h3>
              <span class="text-xs text-gray-400">仅显示当前品种分组</span>
            </div>

            <p v-if="activeGroups.length === 0" class="mt-2 rounded-md bg-amber-50 px-3 py-2 text-sm text-amber-700">
              还没有这个品种的分组，可以先新建一个。
            </p>

            <div class="mt-3">
              <select
                v-model="selectedGroupId"
                class="w-full rounded-md border border-gray-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
              >
                <option :value="null" disabled>请选择目标分组</option>
                <option v-for="group in activeGroups" :key="group.id" :value="group.id">
                  {{ group.name }}
                </option>
              </select>
            </div>

            <div class="mt-2 flex flex-wrap gap-2">
              <button
                v-for="group in activeGroups"
                :key="group.id"
                type="button"
                @click="selectedGroupId = group.id"
                class="rounded-full border px-3 py-1.5 text-sm transition"
                :class="selectedGroupId === group.id ? 'border-emerald-600 bg-emerald-50 text-emerald-700' : 'border-gray-200 bg-white text-gray-600 hover:bg-gray-50'"
              >
                {{ group.name }}
              </button>
            </div>

            <div class="mt-4 flex flex-wrap items-center gap-2">
              <input
                v-model="newGroupName"
                type="text"
                class="min-w-0 flex-1 rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
                placeholder="新建分组，如 持仓候选"
                @keyup.enter="handleCreateBatchGroup"
              />
              <button
                type="button"
                class="rounded-md border border-emerald-600 px-3 py-2 text-sm font-medium text-emerald-700 transition hover:bg-emerald-50 disabled:opacity-40"
                :disabled="creatingGroup"
                @click="handleCreateBatchGroup"
              >
                {{ creatingGroup ? "创建中..." : "新建并选中" }}
              </button>
            </div>

            <div
              v-if="selectedGroup"
              class="mt-4 rounded-lg border border-emerald-300 bg-emerald-50 px-4 py-3"
            >
              <div class="text-xs font-medium text-emerald-700">当前目标分组</div>
              <div class="mt-2 inline-flex items-center gap-2 rounded-full border border-emerald-600 bg-white px-3 py-1.5 text-sm font-medium text-emerald-700">
                <span>{{ selectedGroup.name }}</span>
                <span class="rounded-full bg-emerald-50 px-2 py-0.5 text-xs">已选中</span>
              </div>
            </div>
          </section>

          <p v-if="batchAssignError" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">
            {{ batchAssignError }}
          </p>
        </div>

        <footer class="flex justify-end gap-2 border-t border-gray-100 px-5 py-3">
          <button
            type="button"
            class="rounded-md border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 transition hover:bg-gray-50"
            @click="closeBatchAssignDialog"
          >
            取消
          </button>
          <button
            type="button"
            class="rounded-md bg-emerald-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-emerald-700 disabled:cursor-not-allowed disabled:bg-gray-300"
            :disabled="!selectedGroup || selectedItems.length === 0"
            @click="openBatchAssignConfirm"
          >
            下一步确认
          </button>
        </footer>
      </div>
    </div>

    <!-- Batch assign confirmation dialog -->
    <div
      v-if="batchAssignConfirmOpen"
      class="fixed inset-0 z-[60] flex items-start justify-center overflow-y-auto bg-black/50 p-4 sm:items-center"
      @click.self="closeBatchAssignConfirm"
    >
      <div class="w-full max-w-2xl rounded-xl bg-white shadow-xl">
        <header class="flex items-center justify-between border-b border-gray-100 px-5 py-3">
          <h2 class="text-base font-semibold text-gray-900">确认批量入组</h2>
          <button
            type="button"
            class="rounded-md p-1 text-gray-400 hover:bg-gray-100 hover:text-gray-600"
            @click="closeBatchAssignConfirm"
          >
            <svg class="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
            </svg>
          </button>
        </header>

        <div class="space-y-4 px-5 py-4">
          <div class="rounded-lg border border-emerald-300 bg-emerald-50 px-4 py-3">
            <div class="text-xs font-medium text-emerald-700">目标分组</div>
            <div class="mt-2 inline-flex items-center gap-2 rounded-full border border-emerald-600 bg-white px-3 py-1.5 text-sm font-medium text-emerald-700">
              <span>{{ selectedGroup?.name }}</span>
              <span class="rounded-full bg-emerald-50 px-2 py-0.5 text-xs">将被加入</span>
            </div>
          </div>

          <div class="rounded-lg border border-gray-200 bg-gray-50 p-3">
            <div class="text-xs font-medium text-gray-500">本次将处理</div>
            <div class="mt-1 text-sm text-gray-700">{{ selectedItems.length }} 条标的</div>
            <div class="mt-3 flex flex-wrap gap-2">
              <span
                v-for="item in confirmPreviewItems"
                :key="`${item.type}-${item.code}-confirm`"
                class="inline-flex items-center gap-1 rounded-full bg-white px-2.5 py-1 text-xs text-gray-700 ring-1 ring-gray-200"
              >
                <span class="font-medium text-gray-900">{{ item.name }}</span>
                <span class="font-mono text-gray-400">{{ item.code }}</span>
              </span>
              <button
                v-if="hasSelectedOverflow"
                type="button"
                class="inline-flex items-center rounded-full border border-gray-300 bg-white px-2.5 py-1 text-xs font-medium text-gray-600 hover:bg-gray-100"
                @click="confirmListExpanded = !confirmListExpanded"
              >
                {{ confirmListExpanded ? "收起" : `展开全部（${selectedItems.length}）` }}
              </button>
            </div>
          </div>

          <p v-if="batchAssignError" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">
            {{ batchAssignError }}
          </p>
        </div>

        <footer class="flex justify-end gap-2 border-t border-gray-100 px-5 py-3">
          <button
            type="button"
            class="rounded-md border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 transition hover:bg-gray-50"
            :disabled="batchAssignLoading"
            @click="closeBatchAssignConfirm"
          >
            返回修改
          </button>
          <button
            type="button"
            class="rounded-md bg-emerald-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-emerald-700 disabled:cursor-not-allowed disabled:bg-gray-300"
            :disabled="batchAssignLoading"
            @click="submitBatchAssign"
          >
            {{ batchAssignLoading ? "提交中..." : "确认加入" }}
          </button>
        </footer>
      </div>
    </div>
  </div>
</template>
