<script setup lang="ts">
// 板块 (sector) view.
//
// Lists A-share 板块 by category and adds 筛选 (screening) + 分析 (trend quadrant
// / momentum) over the boards themselves — "which sectors are strongest?".
// Data flows through core_data via two endpoints:
//   * board list / 成分股 -> GET /market/members/{code}  (getMembers)
//   * 筛选 / 分析          -> POST /screening/run         (runScreen / runAnalysis)
// Boards are addressed by NAME and routed to tdx via market=<sector domain>; the
// screening provider resolves the name → numeric board code internally.
// 筛选 uses the shared condition builder composable; 分析 mirrors FuturesView's
// quadrant + momentum tabs. Board / constituent K-lines open in KlineModal.
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue"
import { type MemberItem } from "../api/members"
import { getSectorBoards } from "../api/sectorSync"
import {
  getScreeners,
  runScreen,
  type ScreenerDescriptor,
  type FrequencyOption,
} from "../api/screening"
import { runAnalysis, type AnalysisResult } from "../api/analysis"
import KlineModal from "../components/chart/KlineModal.vue"
import KlineGridModal from "../components/chart/KlineGridModal.vue"
import ConstituentDialog from "../components/chart/ConstituentDialog.vue"
import { useResponsiveTable } from "../composables/useResponsiveTable"
import { useConditionBuilder } from "../composables/useConditionBuilder"
import { useScreenPresets } from "../composables/useScreenPresets"
import ScreenPresetBar from "../components/screening/ScreenPresetBar.vue"

// Category options mirror TDX's board types (core_data ``_BOARD_TYPE_MAP``).
const CATEGORIES = [
  { value: "cn_industry", label: "行业" },
  { value: "cn_concept", label: "概念" },
  { value: "cn_strategy", label: "策略" },
  { value: "cn_sw_l1", label: "申万一级" },
  { value: "cn_sw_l2", label: "申万二级" },
  { value: "cn_sw_l3", label: "申万三级" },
] as const
type Category = (typeof CATEGORIES)[number]["value"]
const category = ref<Category>("cn_industry")
const categoryLabel = computed(
  () => CATEGORIES.find((c) => c.value === category.value)!.label,
)

// --- Board list (main page) ---
const boards = ref<MemberItem[]>([])
const loadingBoards = ref(false)
const boardsError = ref("")
const filter = ref("")
const filteredBoards = computed(() => {
  const q = filter.value.trim()
  if (!q) return boards.value
  return boards.value.filter((b) => b.name.includes(q) || b.code.includes(q))
})
// Board codes are the board NAMES (getMembers returns code=name); used as the
// screening/analysis scope.
const boardCodes = computed(() => boards.value.map((b) => b.name))

// Page mode: plain board list, 筛选 results, or 分析 results.
type View = "list" | "screen" | "analyze"
const view = ref<View>("list")

// Monotonic request id guards against stale responses on category switch.
let boardReqId = 0

async function loadBoards(cat: Category) {
  const reqId = ++boardReqId
  loadingBoards.value = true
  boardsError.value = ""
  boards.value = []
  filter.value = ""
  view.value = "list"
  try {
    const res = await getSectorBoards(cat)
    if (reqId !== boardReqId) return
    boards.value = res.boards
  } catch {
    if (reqId !== boardReqId) return
    boardsError.value = "加载板块列表失败（请先在标的管理 → 板块 → 同步板块）"
  } finally {
    if (reqId === boardReqId) loadingBoards.value = false
  }
}

// --- Screener catalog ---
const screeners = ref<ScreenerDescriptor[]>([])
const frequencies = ref<FrequencyOption[]>([])

// Shared condition builder (see composables/useConditionBuilder).
const {
  conditions,
  nextId,
  screenerParams,
  isMultiFreq,
  multiFreqLabel,
  makeCondition,
  addCondition,
  removeCondition,
  changeScreener,
  addPeriod,
  removePeriod,
} = useConditionBuilder(screeners, frequencies)

// Quick-select presets for this page (server-backed).
const {
  presets,
  loadError: presetLoadError,
  load: loadPresets,
  saveCurrent,
  overwriteByName,
  apply: applyPresetById,
  remove: removePresetById,
} = useScreenPresets("sector", screeners, frequencies, nextId)
const presetWarnings = ref<string[]>([])
const presetFullyInvalid = ref(false)

function onApplyPreset(id: number) {
  const r = applyPresetById(id)
  conditions.value = r.conditions
  presetWarnings.value = r.warnings
  presetFullyInvalid.value = r.fullyInvalid
}
async function onSavePreset() {
  if (!canRun.value) return
  const name = window.prompt("快捷选择名称")?.trim()
  if (!name) return
  const res = await saveCurrent(name, conditions.value)
  if (res.ok) return
  if (res.reason === "conflict") {
    if (window.confirm(`已存在名为「${name}」的快捷选择，是否覆盖？`)) {
      await overwriteByName(name, conditions.value)
    }
  } else {
    window.alert("保存失败，请稍后重试。")
  }
}
async function onRemovePreset(id: number) {
  if (window.confirm("删除该快捷选择？")) await removePresetById(id)
}
function dismissPresetBanner() {
  presetWarnings.value = []
  presetFullyInvalid.value = false
}

const showDialog = ref(false)
const loading = ref(false)
const error = ref("")

// --- 筛选 results (score matrix) ---
interface ScoreRow {
  code: string
  name: string
  scores: Record<string, number>
}
interface LeafColumn {
  key: string
  screener: string
  freq: string
  label: string
}
interface ColumnGroup {
  screener: string
  label: string
  leaves: LeafColumn[]
}
const columnGroups = ref<ColumnGroup[]>([])
const leafColumns = computed<LeafColumn[]>(() =>
  columnGroups.value.flatMap((g) => g.leaves),
)
const { tableClass, firstColHeadClass, firstColCellClass, cellPadClass } = useResponsiveTable(
  computed(() => leafColumns.value.length),
)
const groupStartKeys = computed(
  () => new Set(columnGroups.value.map((g) => g.leaves[0]?.key).filter(Boolean)),
)
const rows = ref<ScoreRow[]>([])
const hasRun = ref(false)

// Batch K-line navigation: click any board name → traverse the current list with ←/→.
interface BatchItem { code: string; name: string }
const batch = ref<{ list: BatchItem[]; index: number } | null>(null)
const batchCurrent = computed(() => (batch.value ? batch.value.list[batch.value.index] : null))
function batchPrev(): void {
  if (batch.value && batch.value.index > 0) batch.value.index--
}
function batchNext(): void {
  if (batch.value && batch.value.index < batch.value.list.length - 1) batch.value.index++
}
// Open from screening results table.
function openBoardKline(code: string): void {
  const list = sortedRows.value
  const index = list.findIndex((r) => r.code === code)
  if (index >= 0) {
    batch.value = { list, index }
  } else {
    batch.value = { list: [{ code, name: code }], index: 0 }
  }
}
// Open from board list (uses filteredBoards as the batch source).
function openBoardKlineFromList(name: string): void {
  const list = filteredBoards.value
  const index = list.findIndex((b) => b.name === name)
  if (index >= 0) {
    batch.value = { list: list.map((b) => ({ code: b.name, name: b.name })), index }
  } else {
    batch.value = { list: [{ code: name, name }], index: 0 }
  }
}
// Open from analysis quadrant (traverse the group's rows).
function openAnalysisKline(code: string): void {
  // Flatten all analysis rows (all groups) as batch.
  const list = analysisRows.value.map((r) => ({ code: r.code, name: r.name }))
  const index = list.findIndex((r) => r.code === code)
  batch.value = { list, index: Math.max(index, 0) }
}
// Open from momentum table (traverse sorted momentum rows).
function openMomentumKline(code: string): void {
  const list = sortedMomentumRows.value.map((r) => ({ code: r.code, name: r.name }))
  const index = list.findIndex((r) => r.code === code)
  batch.value = { list, index: Math.max(index, 0) }
}

// Leaf-column keys whose request is still in flight (per-column loading state).
const loadingKeys = ref<string[]>([])
const sortKey = ref<string>("")
const sortDir = ref<"desc" | "asc">("desc")

const sortedRows = computed<ScoreRow[]>(() => {
  const key = sortKey.value
  if (!key) return rows.value
  const sign = sortDir.value === "desc" ? 1 : -1
  return [...rows.value].sort((a, b) => {
    const av = a.scores[key]
    const bv = b.scores[key]
    if (av === undefined) return bv === undefined ? 0 : 1
    if (bv === undefined) return -1
    return (bv - av) * sign
  })
})
function toggleSort(key: string) {
  if (sortKey.value === key) {
    sortDir.value = sortDir.value === "desc" ? "asc" : "desc"
  } else {
    sortKey.value = key
    sortDir.value = "desc"
  }
}
function formatScore(v: number): string {
  return Number.isInteger(v) ? String(v) : v.toFixed(2)
}
function scoreColor(v: number): string {
  if (v > 0) return "text-red-600"
  if (v < 0) return "text-green-600"
  return "text-gray-900"
}

const canRun = computed(
  () =>
    boardCodes.value.length > 0 &&
    (conditions.value.length === 0 || conditions.value.every((c) => c.periods.length > 0)) &&
    !loading.value,
)

// Drop blank range bounds so an empty field means "no filter".
function cleanParams(raw: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(raw)) {
    if (v === "" || v === null || v === undefined) continue
    out[k] = v
  }
  return out
}

let screenReqId = 0
async function run() {
  if (!canRun.value) return
  loading.value = true
  error.value = ""
  view.value = "screen"

  const codes = boardCodes.value

  // No conditions: just list all boards without screening.
  if (conditions.value.length === 0) {
    rows.value = boards.value.map((b) => ({ code: b.code, name: b.name, scores: {} }))
    columnGroups.value = []
    hasRun.value = true
    showDialog.value = false
    loading.value = false
    return
  }

  // Flatten the condition builder into one leaf per indicator × period.
  interface Leaf {
    key: string
    screener: string
    freq: string
    label: string
    params: Record<string, unknown>
  }
  const groupsLayout = conditions.value.map((c) => {
    const label = screeners.value.find((s) => s.name === c.screener)?.label ?? c.screener
    const leaves: Leaf[] = c.periods.map((p) => {
      const freqLabel = isMultiFreq(c.screener)
        ? multiFreqLabel(c.screener)
        : frequencies.value.find((f) => f.value === p.freq)?.label ?? p.freq
      const enumParts = screenerParams(c.screener)
        .filter((sp) => sp.type === "enum" && p.params[sp.name] != null)
        .map((sp) => {
          const opt = sp.options?.find((o) => o.value === p.params[sp.name])
          return opt?.label ?? String(p.params[sp.name])
        })
      return {
        key: `${c.id}:${p.id}`,
        screener: c.screener,
        freq: p.freq,
        label: enumParts.length ? `${enumParts.join(" ")} ${freqLabel}` : freqLabel,
        params: cleanParams(p.params),
      }
    })
    return { screener: c.screener, label, leaves }
  })
  const leaves = groupsLayout.flatMap((g) => g.leaves)

  columnGroups.value = groupsLayout.map((g) => ({
    screener: g.screener,
    label: g.label,
    leaves: g.leaves.map((l) => ({
      key: l.key,
      screener: l.screener,
      freq: l.freq,
      label: l.label,
    })),
  }))
  rows.value = []
  loadingKeys.value = leaves.map((l) => l.key)
  hasRun.value = true
  showDialog.value = false
  sortKey.value = leaves[0]?.key ?? ""
  sortDir.value = "desc"

  const reqId = ++screenReqId

  // Per-leaf hit maps; the visible rows are the intersection (AND) of codes
  // that hit in EVERY completed leaf.
  const hits = new Map<string, Map<string, { name: string; score: number }>>()

  function rebuild() {
    const completed = leaves.filter((l) => hits.has(l.key))
    if (!completed.length) {
      rows.value = []
      return
    }
    let intersectedCodes: string[] | null = null
    for (const l of completed) {
      const m = hits.get(l.key)!
      intersectedCodes = intersectedCodes === null ? [...m.keys()] : intersectedCodes.filter((c) => m.has(c))
    }
    const out: ScoreRow[] = []
    for (const code of intersectedCodes ?? []) {
      const scores: Record<string, number> = {}
      let name = code
      for (const l of completed) {
        const hit = hits.get(l.key)!.get(code)!
        scores[l.key] = hit.score
        name = hit.name
      }
      out.push({ code, name, scores })
    }
    rows.value = out
  }

  await Promise.all(
    leaves.map((l) =>
      runScreen({
        group_ids: [],
        codes,
        market: category.value,
        screener: l.screener,
        frequency: l.freq,
        params: l.params,
      })
        .then((res) => {
          if (reqId !== screenReqId) return
          const m = new Map<string, { name: string; score: number }>()
          for (const r of res.results) m.set(r.code, { name: r.name, score: r.score })
          hits.set(l.key, m)
          rebuild()
        })
        .catch((e: unknown) => {
          if (reqId !== screenReqId) return
          const detail =
            (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
          error.value = error.value || detail || "部分条件筛选失败"
        })
        .finally(() => {
          loadingKeys.value = loadingKeys.value.filter((v) => v !== l.key)
        }),
    ),
  )
  loading.value = false
}

// --- 分析 (trend quadrant + momentum), mirrors FuturesView ---
const analysisTab = ref<"quadrant" | "momentum">("quadrant")
const showAnalysisPicker = ref(false)
const analyzing = ref(false)
const analysisError = ref("")
const analysisRows = ref<AnalysisResult[]>([])
const analysisSkipped = ref<string[]>([])
const ANALYSIS_GROUPS = [
  { group: 1, badge: "①", short: "多", long: "多", hint: "短期与长期趋势均向上" },
  { group: 2, badge: "②", short: "多", long: "空", hint: "短期向上、长期向下" },
  { group: 3, badge: "③", short: "空", long: "多", hint: "短期向下、长期向上" },
  { group: 4, badge: "④", short: "空", long: "空", hint: "短期与长期趋势均向下" },
]
const analysisGroups = computed(() =>
  ANALYSIS_GROUPS.map((g) => ({
    ...g,
    rows: analysisRows.value.filter((r) => r.group === g.group),
  })),
)

interface MomentumRow {
  code: string
  name: string
  score: number
  tier: number
  signal: string
  momentum_20d: number | null
  momentum_40d: number | null
  momentum_60d: number | null
  momentum_126d: number | null
  return_126d: number | null
}
const momentumRows = ref<MomentumRow[]>([])
const momentumSkipped = ref<string[]>([])
const momentumError = ref("")
const momentumSortKey = ref<string>("score")
const momentumSortDir = ref<"desc" | "asc">("desc")

function toggleMomentumSort(key: string) {
  if (momentumSortKey.value === key) {
    momentumSortDir.value = momentumSortDir.value === "desc" ? "asc" : "desc"
  } else {
    momentumSortKey.value = key
    momentumSortDir.value = "desc"
  }
}
const sortedMomentumRows = computed(() => {
  const key = momentumSortKey.value
  const sign = momentumSortDir.value === "desc" ? 1 : -1
  return [...momentumRows.value].sort((a, b) => {
    const av = (a as Record<string, unknown>)[key]
    const bv = (b as Record<string, unknown>)[key]
    if (av == null) return bv == null ? 0 : 1
    if (bv == null) return -1
    return ((bv as number) - (av as number)) * sign
  })
})
function dirColor(d: string): string {
  return d === "多" ? "text-red-600" : "text-green-600"
}

function tierColor(tier: number): string {
  if (tier >= 8) return "text-red-600 font-bold"
  if (tier >= 5) return "text-red-500"
  if (tier >= 3) return "text-yellow-600"
  if (tier >= 1) return "text-green-500"
  return "text-green-600 font-bold"
}

function formatMomentum(v: number | null): string {
  if (v == null) return "—"
  return v.toFixed(1)
}

let analysisReqId = 0
async function analyze(tab: "quadrant" | "momentum") {
  const reqId = ++analysisReqId
  analysisTab.value = tab
  view.value = "analyze"
  analyzing.value = true
  const codes = boardCodes.value
  if (!codes.length) {
    analysisError.value = "当前板块分类无成分"
    analyzing.value = false
    return
  }
  const scope = { group_ids: [] as number[], codes, market: category.value }

  if (tab === "quadrant") {
    analysisError.value = ""
    try {
      const res = await runAnalysis(scope)
      if (reqId !== analysisReqId) return
      analysisRows.value = res.results
      analysisSkipped.value = res.skipped
    } catch (e: unknown) {
      if (reqId !== analysisReqId) return
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      analysisError.value = detail || "趋势分析失败"
      analysisRows.value = []
      analysisSkipped.value = []
    }
  } else {
    momentumError.value = ""
    momentumSortKey.value = "score"
    momentumSortDir.value = "desc"
    try {
      const res = await runScreen({ ...scope, screener: "momentum", frequency: "1d", params: {} })
      if (reqId !== analysisReqId) return
      momentumRows.value = res.results.map((r) => ({
        code: r.code,
        name: r.name,
        score: r.score,
        tier: (r.snapshot.tier as number) ?? 0,
        signal: (r.snapshot.signal as string) ?? "weak",
        momentum_20d: (r.snapshot.momentum_20d as number | null) ?? null,
        momentum_40d: (r.snapshot.momentum_40d as number | null) ?? null,
        momentum_60d: (r.snapshot.momentum_60d as number | null) ?? null,
        momentum_126d: (r.snapshot.momentum_126d as number | null) ?? null,
        return_126d: (r.snapshot.return_126d as number | null) ?? null,
      }))
      momentumSkipped.value = res.skipped
    } catch (e: unknown) {
      if (reqId !== analysisReqId) return
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      momentumError.value = detail || "动量分析失败"
      momentumRows.value = []
      momentumSkipped.value = []
    }
  }
  if (reqId === analysisReqId) analyzing.value = false
}

function pickAnalysis(tab: "quadrant" | "momentum") {
  showAnalysisPicker.value = false
  analyze(tab)
}

function clearResults() {
  view.value = "list"
  rows.value = []
  columnGroups.value = []
  hasRun.value = false
  analysisRows.value = []
  momentumRows.value = []
  error.value = ""
  analysisError.value = ""
  momentumError.value = ""
}

// --- 成分股 explorer (shared ConstituentDialog; market routes the board load) ---
const constituentBoard = ref<{ code: string; name: string } | null>(null)
function openConstituents(name: string) {
  constituentBoard.value = { code: name, name }
}

// 成分股 button inside the K-line modal. ConstituentDialog renders at z-40
// (beneath this z-50 KlineModal), so close the chart first, then open the
// constituent browser — from which individual constituent K-lines can be
// reopened on top (cover-return).
function openConstituentsFromKline() {
  if (!batchCurrent.value) return
  const name = batchCurrent.value.name
  batch.value = null
  openConstituents(name)
}

// 图片墙 (batch K-line grid): shows the screened boards when a 筛选 has run,
// otherwise the whole category — usable without screening first.
const showGrid = ref(false)
const gridItems = computed(() => {
  const src = rows.value.length ? sortedRows.value : boards.value
  return src.map((b) => ({ code: b.code, name: b.name, market: category.value }))
})
const gridTitle = computed(() =>
  `${categoryLabel.value}板块${rows.value.length ? "（筛选）" : ""}`,
)

function onEsc(e: KeyboardEvent) {
  if (e.key !== "Escape") return
  if (batch.value) return
  if (showDialog.value) {
    showDialog.value = false
    return
  }
  if (constituentBoard.value) return // ConstituentDialog handles its own ESC
}

function openDialog() {
  error.value = ""
  showDialog.value = true
}

onMounted(async () => {
  window.addEventListener("keydown", onEsc)
  try {
    const catalog = await getScreeners()
    screeners.value = catalog.screeners
    frequencies.value = catalog.frequencies
    if (catalog.screeners.length) conditions.value = [makeCondition(catalog.screeners[0].name)]
    await loadPresets()
  } catch {
    // 筛选/分析 will be unavailable; board list still loads.
  }
  loadBoards(category.value)
})
onBeforeUnmount(() => window.removeEventListener("keydown", onEsc))
watch(category, (cat) => loadBoards(cat))
</script>

<template>
  <div>
    <!-- Toolbar: [行业▾][筛选][分析][图片墙][筛选板块…] -->
    <div class="flex flex-wrap items-center gap-2">
      <select
        v-model="category"
        class="rounded-md border border-gray-300 px-2.5 py-1.5 text-sm font-medium text-gray-700 focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
      >
        <option v-for="cat in CATEGORIES" :key="cat.value" :value="cat.value">{{ cat.label }}</option>
      </select>
      <button
        type="button"
        :disabled="!boardCodes.length"
        @click="openDialog"
        class="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md bg-blue-600 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-gray-300"
      >
        <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
          <path stroke-linecap="round" stroke-linejoin="round" d="M3 4h18M6 12h12M10 20h4" />
        </svg>
        筛选
      </button>
      <div class="relative">
        <button
          type="button"
          :disabled="!boardCodes.length || analyzing"
          @click="showAnalysisPicker = !showAnalysisPicker"
          class="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md border border-blue-600 bg-white px-3 py-1.5 text-sm font-medium text-blue-600 transition hover:bg-blue-50 disabled:cursor-not-allowed disabled:border-gray-300 disabled:text-gray-400"
        >
          <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M3 17l6-6 4 4 7-8" />
          </svg>
          {{ analyzing ? "分析中..." : "分析" }}
          <svg class="h-3.5 w-3.5 transition-transform" :class="showAnalysisPicker ? 'rotate-180' : ''" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M6 9l6 6 6-6" />
          </svg>
        </button>
        <!-- Strategy picker dropdown -->
        <div
          v-if="showAnalysisPicker"
          class="absolute left-0 top-full z-20 mt-1 w-48 rounded-lg border border-gray-200 bg-white py-1 shadow-lg"
        >
          <button
            type="button"
            @click="pickAnalysis('quadrant')"
            class="flex w-full items-center gap-2 px-4 py-2.5 text-left text-sm text-gray-700 transition hover:bg-blue-50"
          >
            <svg class="h-4 w-4 shrink-0 text-blue-500" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="M4 4h7v7H4zM13 4h7v7h-7zM4 13h7v7H4zM13 13h7v7h-7z" />
            </svg>
            <div>
              <div class="font-medium">趋势象限</div>
              <div class="text-xs text-gray-400">短期/长期趋势四象限</div>
            </div>
          </button>
          <button
            type="button"
            @click="pickAnalysis('momentum')"
            class="flex w-full items-center gap-2 px-4 py-2.5 text-left text-sm text-gray-700 transition hover:bg-blue-50"
          >
            <svg class="h-4 w-4 shrink-0 text-orange-500" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="M13 7h8m0 0v8m0-8l-8 8-4-4-6 6" />
            </svg>
            <div>
              <div class="font-medium">动量排名</div>
              <div class="text-xs text-gray-400">多周期动量强弱排序</div>
            </div>
          </button>
        </div>
        <!-- Click outside to close -->
        <div v-if="showAnalysisPicker" class="fixed inset-0 z-10" @click="showAnalysisPicker = false" />
      </div>
      <button
        type="button"
        :disabled="!boardCodes.length"
        title="批量查看板块 K线"
        @click="showGrid = true"
        class="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md border border-gray-300 bg-white px-3 py-1.5 text-sm font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
      >
        <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
          <path stroke-linecap="round" stroke-linejoin="round" d="M4 5h6v6H4zM14 5h6v6h-6zM4 15h6v4H4zM14 15h6v4h-6z" />
        </svg>
        图片墙
      </button>
      <input
        v-model="filter"
        type="search"
        placeholder="筛选板块…"
        class="rounded-md border border-gray-300 px-2.5 py-1.5 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
      />
      <span v-if="boards.length" class="ml-auto text-sm text-gray-500">
        共 <strong class="text-gray-900">{{ boards.length }}</strong> 个板块
      </span>
    </div>

    <p v-if="boardsError" class="mt-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ boardsError }}
    </p>

    <!-- Board list -->
    <section
      v-if="view === 'list'"
      class="mt-4 overflow-hidden rounded-xl border border-gray-200 bg-white shadow-sm"
    >
      <table v-if="filteredBoards.length" class="w-full text-left text-sm">
        <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase tracking-wide text-gray-500">
          <tr>
            <th class="w-12 px-4 py-3 font-medium">#</th>
            <th class="px-4 py-3 font-medium">板块名称</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-gray-100">
          <tr
            v-for="(b, i) in filteredBoards"
            :key="b.code"
            class="group transition hover:bg-blue-50/40"
          >
            <td class="px-4 py-3 tabular-nums text-gray-300 transition group-hover:text-gray-400">{{ i + 1 }}</td>
            <td class="px-4 py-3">
              <div class="flex items-center gap-3">
                <button
                  type="button"
                  class="font-medium text-blue-600 hover:text-blue-800 hover:underline"
                  :title="`查看 ${b.name} K线`"
                  @click="openBoardKlineFromList(b.name)"
                >
                  {{ b.name }}
                </button>
                <button
                  type="button"
                  class="rounded-md border border-gray-200 bg-white px-2 py-0.5 text-xs font-medium text-gray-500 transition hover:border-blue-200 hover:bg-blue-50 hover:text-blue-600"
                  :title="`查看 ${b.name} 成分股`"
                  @click="openConstituents(b.name)"
                >
                  成分股
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else class="px-4 py-16 text-center text-sm text-gray-400">
        {{ loadingBoards ? "加载中…" : boards.length ? "没有匹配的板块。" : "暂无板块数据。" }}
      </p>
    </section>

    <!-- 筛选 results: score matrix -->
    <section v-else-if="view === 'screen'" class="mt-4">
      <div class="mb-3 flex items-center gap-3">
        <button type="button" class="text-sm text-gray-500 hover:text-gray-700" @click="clearResults">← 返回板块</button>
        <span class="text-sm text-gray-500">
          筛选结果：命中 <strong class="text-gray-900">{{ rows.length }}</strong> 个板块
          <template v-if="leafColumns.length"> · {{ leafColumns.length }} 个条件</template>
          <template v-if="loadingKeys.length"> · 筛选中…</template>
        </span>
      </div>
      <p v-if="error" class="mb-3 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>
      <div class="overflow-x-auto rounded-xl border border-gray-200 bg-white shadow-sm">
        <table v-if="hasRun" class="w-full text-left text-sm" :class="[tableClass, cellPadClass]">
          <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500">
            <tr>
              <th rowspan="2" class="whitespace-nowrap px-2 py-3 font-medium sm:px-4" :class="firstColHeadClass">板块</th>
              <th v-for="g in columnGroups" :key="g.screener" :colspan="g.leaves.length" class="border-l px-2 py-2 text-center font-medium sm:px-4" :class="groupStartKeys.has(g.leaves[0]?.key) ? 'border-l-gray-200' : ''">
                {{ g.label }}
              </th>
            </tr>
            <tr>
              <template v-for="g in columnGroups" :key="g.screener + '-leaves'">
                <th v-for="leaf in g.leaves" :key="leaf.key" class="border-l border-l-gray-100 px-2 py-2 font-medium sm:px-4">
                  <button type="button" class="inline-flex items-center gap-1 uppercase hover:text-gray-700" @click="toggleSort(leaf.key)">
                    {{ leaf.label }}
                    <span v-if="sortKey === leaf.key" class="text-gray-400">{{ sortDir === "desc" ? "↓" : "↑" }}</span>
                    <span v-if="loadingKeys.includes(leaf.key)" class="ml-1 text-gray-300">…</span>
                  </button>
                </th>
              </template>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in sortedRows" :key="row.code" class="border-b border-gray-100 hover:bg-gray-50">
              <td class="px-2 py-2 sm:px-4" :class="firstColCellClass">
                <div class="flex items-center gap-2">
                  <button type="button" class="text-blue-600 hover:text-blue-800 hover:underline" @click="openBoardKline(row.code)">{{ row.name }}</button>
                  <button type="button" class="rounded-md border border-gray-300 bg-white px-2 py-0.5 text-xs font-medium text-gray-700 transition hover:bg-gray-50" :title="`查看 ${row.name} 成分股`" @click="openConstituents(row.code)">成分股</button>
                </div>
              </td>
              <td v-for="leaf in leafColumns" :key="leaf.key" class="px-2 py-2 text-center sm:px-4" :class="groupStartKeys.has(leaf.key) ? 'border-l border-l-gray-200' : ''">
                <span v-if="row.scores[leaf.key] !== undefined" :class="scoreColor(row.scores[leaf.key])" class="font-medium">{{ formatScore(row.scores[leaf.key]) }}</span>
                <span v-else-if="loadingKeys.includes(leaf.key)" class="text-gray-300">…</span>
                <span v-else class="text-gray-300">—</span>
              </td>
            </tr>
            <tr v-if="!rows.length">
              <td :colspan="leafColumns.length + 1" class="px-4 py-10 text-center text-sm text-gray-400">{{ loadingKeys.length ? "加载中…" : "没有命中的板块。" }}</td>
            </tr>
          </tbody>
        </table>
        <p v-else class="px-4 py-10 text-center text-sm text-gray-400">
          点击「筛选」选择指标与周期，运行后在此查看结果。
        </p>
      </div>
    </section>

    <!-- 分析 results: quadrant + momentum -->
    <section v-else class="mt-4">
      <div class="mb-3 flex flex-wrap items-center gap-3">
        <button type="button" class="text-sm text-gray-500 hover:text-gray-700" @click="clearResults">← 返回板块</button>
        <div class="flex rounded-md border border-gray-200 bg-white p-0.5">
          <button type="button" :class="['rounded px-2.5 py-1 text-sm font-medium transition', analysisTab === 'quadrant' ? 'bg-blue-600 text-white' : 'text-gray-600 hover:bg-gray-50']" @click="analyze('quadrant')">趋势象限</button>
          <button type="button" :class="['rounded px-2.5 py-1 text-sm font-medium transition', analysisTab === 'momentum' ? 'bg-blue-600 text-white' : 'text-gray-600 hover:bg-gray-50']" @click="analyze('momentum')">动量排名</button>
        </div>
        <span v-if="analyzing" class="text-sm text-gray-400">分析中…</span>
      </div>

      <!-- Quadrant -->
      <template v-if="analysisTab === 'quadrant'">
        <p v-if="analysisError" class="mb-3 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">{{ analysisError }}</p>
        <p v-else-if="analysisSkipped.length" class="mb-3 text-xs text-gray-400">未解析板块：{{ analysisSkipped.join("、") }}</p>
        <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
          <div v-for="g in analysisGroups" :key="g.group" class="rounded-xl border border-gray-200 bg-white p-4 shadow-sm">
            <div class="mb-2 flex items-center gap-2">
              <span class="text-lg font-semibold text-gray-900">{{ g.badge }}</span>
              <span :class="dirColor(g.short)" class="text-sm font-medium">短{{ g.short }}</span>
              <span :class="dirColor(g.long)" class="text-sm font-medium">长{{ g.long }}</span>
              <span class="ml-auto text-xs text-gray-400">{{ g.rows.length }} 个</span>
            </div>
            <p class="mb-2 text-xs text-gray-400">{{ g.hint }}</p>
            <ul class="space-y-0.5">
              <li v-for="r in g.rows" :key="r.code">
                <button type="button" class="flex w-full items-center gap-2 rounded px-1 py-0.5 text-left text-sm hover:bg-gray-50" @click="openAnalysisKline(r.code)">
                  <span class="min-w-0 flex-1 truncate text-gray-900">{{ r.name }}</span>
                  <span class="shrink-0 text-xs tabular-nums text-gray-400">{{ r.short_score.toFixed(1) }} / {{ r.long_score.toFixed(1) }}</span>
                </button>
              </li>
              <li v-if="!g.rows.length" class="py-2 text-center text-xs text-gray-300">—</li>
            </ul>
          </div>
        </div>
      </template>

      <!-- Momentum -->
      <template v-else>
        <p v-if="momentumError" class="mb-3 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">{{ momentumError }}</p>
        <p v-else-if="momentumSkipped.length" class="mb-3 text-xs text-gray-400">未解析板块：{{ momentumSkipped.join("、") }}</p>
        <div class="overflow-hidden rounded-xl border border-gray-200 bg-white shadow-sm">
          <table class="w-full text-left text-sm">
            <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500">
              <tr>
                <th class="px-4 py-2.5 font-medium">板块</th>
                <th class="px-4 py-2.5 font-medium">
                  <button type="button" @click="toggleMomentumSort('score')" class="inline-flex items-center gap-1 hover:text-gray-700">
                    排名分
                    <span v-if="momentumSortKey === 'score'" class="text-gray-400">{{ momentumSortDir === "desc" ? "↓" : "↑" }}</span>
                  </button>
                </th>
                <th class="px-4 py-2.5 font-medium">
                  <button type="button" @click="toggleMomentumSort('tier')" class="inline-flex items-center gap-1 hover:text-gray-700">
                    档位
                    <span v-if="momentumSortKey === 'tier'" class="text-gray-400">{{ momentumSortDir === "desc" ? "↓" : "↑" }}</span>
                  </button>
                </th>
                <th class="px-4 py-2.5 font-medium text-center">信号</th>
                <th class="border-l border-gray-200 px-4 py-2.5 font-medium">
                  <button type="button" @click="toggleMomentumSort('momentum_20d')" class="inline-flex items-center gap-1 hover:text-gray-700">
                    20日
                    <span v-if="momentumSortKey === 'momentum_20d'" class="text-gray-400">{{ momentumSortDir === "desc" ? "↓" : "↑" }}</span>
                  </button>
                </th>
                <th class="px-4 py-2.5 font-medium">
                  <button type="button" @click="toggleMomentumSort('momentum_40d')" class="inline-flex items-center gap-1 hover:text-gray-700">
                    40日
                    <span v-if="momentumSortKey === 'momentum_40d'" class="text-gray-400">{{ momentumSortDir === "desc" ? "↓" : "↑" }}</span>
                  </button>
                </th>
                <th class="px-4 py-2.5 font-medium">
                  <button type="button" @click="toggleMomentumSort('momentum_60d')" class="inline-flex items-center gap-1 hover:text-gray-700">
                    60日
                    <span v-if="momentumSortKey === 'momentum_60d'" class="text-gray-400">{{ momentumSortDir === "desc" ? "↓" : "↑" }}</span>
                  </button>
                </th>
                <th class="px-4 py-2.5 font-medium">
                  <button type="button" @click="toggleMomentumSort('momentum_126d')" class="inline-flex items-center gap-1 hover:text-gray-700">
                    126日
                    <span v-if="momentumSortKey === 'momentum_126d'" class="text-gray-400">{{ momentumSortDir === "desc" ? "↓" : "↑" }}</span>
                  </button>
                </th>
                <th class="border-l border-gray-200 px-4 py-2.5 font-medium">
                  <button type="button" @click="toggleMomentumSort('return_126d')" class="inline-flex items-center gap-1 hover:text-gray-700">
                    半年涨幅
                    <span v-if="momentumSortKey === 'return_126d'" class="text-gray-400">{{ momentumSortDir === "desc" ? "↓" : "↑" }}</span>
                  </button>
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in sortedMomentumRows" :key="r.code" class="border-b border-gray-100 last:border-0">
                <td class="px-4 py-2">
                  <button type="button" class="text-blue-600 hover:text-blue-800 hover:underline" @click="openMomentumKline(r.code)">{{ r.name }}</button>
                </td>
                <td class="px-4 py-2 font-medium" :class="scoreColor(r.score)">{{ r.score.toFixed(2) }}</td>
                <td class="px-4 py-2" :class="tierColor(r.tier)">{{ r.tier }}</td>
                <td class="px-4 py-2 text-center">
                  <span v-if="r.signal === 'strong'" class="inline-block rounded-full bg-red-50 px-2 py-0.5 text-xs font-medium text-red-600">强势</span>
                  <span v-else-if="r.signal === 'bullish'" class="inline-block rounded-full bg-orange-50 px-2 py-0.5 text-xs font-medium text-orange-600">偏多</span>
                  <span v-else-if="r.signal === 'bearish'" class="inline-block rounded-full bg-blue-50 px-2 py-0.5 text-xs font-medium text-blue-600">偏空</span>
                  <span v-else class="inline-block rounded-full bg-green-50 px-2 py-0.5 text-xs font-medium text-green-600">弱势</span>
                </td>
                <td class="border-l border-gray-200 px-4 py-2 font-medium" :class="r.momentum_20d != null ? scoreColor(r.momentum_20d) : ''">{{ formatMomentum(r.momentum_20d) }}</td>
                <td class="px-4 py-2 font-medium" :class="r.momentum_40d != null ? scoreColor(r.momentum_40d) : ''">{{ formatMomentum(r.momentum_40d) }}</td>
                <td class="px-4 py-2 font-medium" :class="r.momentum_60d != null ? scoreColor(r.momentum_60d) : ''">{{ formatMomentum(r.momentum_60d) }}</td>
                <td class="px-4 py-2 font-medium" :class="r.momentum_126d != null ? scoreColor(r.momentum_126d) : ''">{{ formatMomentum(r.momentum_126d) }}</td>
                <td class="border-l border-gray-200 px-4 py-2 font-medium" :class="r.return_126d != null ? scoreColor(r.return_126d) : ''">{{ r.return_126d != null ? r.return_126d.toFixed(2) + "%" : "—" }}</td>
              </tr>
              <tr v-if="!momentumRows.length">
                <td colspan="9" class="px-4 py-10 text-center text-sm text-gray-400">{{ analyzing ? "分析中…" : "暂无数据。" }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </section>

    <!-- 筛选 condition builder dialog -->
    <div v-if="showDialog" class="fixed inset-0 z-40 flex items-start justify-center overflow-y-auto bg-black/40 p-4 sm:items-center" @click.self="showDialog = false">
      <div class="w-full max-w-lg rounded-xl bg-white shadow-xl sm:max-w-2xl lg:max-w-3xl">
        <header class="flex items-center justify-between border-b border-gray-100 px-5 py-3">
          <h2 class="text-base font-semibold text-gray-900">{{ categoryLabel }}板块筛选</h2>
          <button type="button" class="rounded-md p-1 text-gray-400 hover:bg-gray-100 hover:text-gray-600" @click="showDialog = false">✕</button>
        </header>
        <div class="max-h-[70vh] space-y-6 overflow-y-auto px-5 py-4">
          <!-- Quick-select presets -->
          <ScreenPresetBar
            :presets="presets"
            :load-error="presetLoadError"
            :can-save="canRun"
            :warnings="presetWarnings"
            :fully-invalid="presetFullyInvalid"
            @apply="onApplyPreset"
            @save="onSavePreset"
            @remove="onRemovePreset"
            @dismiss="dismissPresetBanner"
          />

          <!-- Conditions: each indicator picks its own periods & ranges (AND) -->
          <div>
            <div class="flex items-center justify-between gap-2">
              <h3 class="text-sm font-semibold text-gray-700">筛选条件</h3>
              <button
                type="button"
                @click="addCondition"
                class="inline-flex items-center gap-1 rounded-md border border-blue-600 px-2.5 py-1 text-xs font-medium text-blue-600 transition hover:bg-blue-50"
              >
                + 指标
              </button>
            </div>
            <p class="mt-2 text-xs text-gray-400">对当前 {{ boards.length }} 个板块运行；列表只显示同时满足所有条件的。</p>
            <div class="mt-3 space-y-3">
              <div v-for="(cond, ci) in conditions" :key="cond.id">
                <!-- Indicator picker + remove -->
                <div class="flex items-center gap-2 px-1 py-1.5">
                  <span class="text-xs tabular-nums text-gray-300">{{ ci + 1 }}</span>
                  <select
                    :value="cond.screener"
                    @change="changeScreener(cond, ($event.target as HTMLSelectElement).value)"
                    class="flex-1 rounded-md border border-gray-300 px-2 py-1.5 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
                  >
                    <option v-for="s in screeners" :key="s.name" :value="s.name">
                      {{ s.label }}
                    </option>
                  </select>
                  <button
                    type="button"
                    @click="removeCondition(cond.id)"
                    class="rounded-md p-1 text-gray-400 transition hover:bg-gray-200 hover:text-gray-600 disabled:cursor-not-allowed disabled:opacity-40"
                    title="删除指标"
                  >
                    <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
                    </svg>
                  </button>
                </div>

                <!-- Period rows -->
                <div class="space-y-1.5 pl-5">
                  <div
                    v-for="p in cond.periods"
                    :key="p.id"
                    class="flex flex-wrap items-center gap-x-3 gap-y-2 px-1 py-1.5 sm:flex-nowrap"
                  >
                    <select
                      v-if="!isMultiFreq(cond.screener)"
                      v-model="p.freq"
                      class="shrink-0 rounded-md border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
                    >
                      <option v-for="f in frequencies" :key="f.value" :value="f.value">
                        {{ f.label }}
                      </option>
                    </select>
                    <span
                      v-else
                      class="shrink-0 rounded-md bg-gray-100 px-2 py-1 text-sm text-gray-500"
                      title="该指标使用固定的多周期组合，无需选择周期"
                      >{{ multiFreqLabel(cond.screener) }}</span
                    >

                    <template v-for="param in screenerParams(cond.screener)" :key="param.name">
                      <label class="flex shrink-0 items-center gap-1 text-xs text-gray-600">
                        <span class="whitespace-nowrap">{{ param.label }}</span>
                        <select
                          v-if="param.type === 'enum'"
                          v-model="p.params[param.name]"
                          class="rounded-md border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
                        >
                          <option v-for="opt in param.options || []" :key="String(opt.value)" :value="opt.value">
                            {{ opt.label }}
                          </option>
                        </select>
                        <input
                          v-else
                          v-model.number="p.params[param.name]"
                          type="number"
                          placeholder="不限"
                          :min="param.min ?? undefined"
                          :max="param.max ?? undefined"
                          :step="param.type === 'float' ? 'any' : 1"
                          class="w-20 rounded-md border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
                        />
                      </label>
                    </template>

                    <button
                      type="button"
                      @click="removePeriod(cond, p.id)"
                      :disabled="cond.periods.length === 1"
                      class="ml-auto rounded-md p-1 text-gray-400 transition hover:bg-gray-200 hover:text-gray-600 disabled:cursor-not-allowed disabled:opacity-40"
                      title="删除周期"
                    >
                      <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
                        <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
                      </svg>
                    </button>
                  </div>

                  <button
                    type="button"
                    @click="addPeriod(cond)"
                    class="text-xs font-medium text-blue-600 transition hover:text-blue-700"
                  >
                    + 周期
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>

        <footer class="flex justify-end gap-2 border-t border-gray-100 px-5 py-3">
          <button
            type="button"
            class="rounded-md border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 transition hover:bg-gray-50"
            @click="showDialog = false"
          >
            取消
          </button>
          <button
            type="button"
            :disabled="!canRun"
            @click="run"
            class="rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-gray-300"
          >
            {{ loading ? "筛选中..." : "运行筛选" }}
          </button>
        </footer>
      </div>
    </div>

    <!-- 成分股 explorer (shared ConstituentDialog; market routes the board load) -->
    <ConstituentDialog
      v-if="constituentBoard"
      :code="constituentBoard.code"
      :name="constituentBoard.name"
      :market="category"
      @close="constituentBoard = null"
    />

    <!-- Batch K-line modal with prev/next navigation -->
    <KlineModal
      v-if="batchCurrent && batch"
      :key="batchCurrent.code"
      :symbol="batchCurrent.code"
      :name="`${batchCurrent.name}（${categoryLabel}板块）`"
      :market="category"
      :position="batch.list.length > 1 ? `${batch.index + 1} / ${batch.list.length}` : ''"
      :has-prev="batch.index > 0"
      :has-next="batch.index < batch.list.length - 1"
      :show-constituents="true"
      @close="batch = null"
      @prev="batchPrev"
      @next="batchNext"
      @constituents="openConstituentsFromKline"
    />

    <!-- 图片墙: batch K-line grid — screened boards if a 筛选 ran, else the whole category -->
    <KlineGridModal
      v-if="showGrid"
      :title="gridTitle"
      :items="gridItems"
      @close="showGrid = false"
    />
  </div>
</template>
