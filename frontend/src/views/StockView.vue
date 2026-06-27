<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue"
import {
  listGroups,
  listGroupInstruments,
  listMemberships,
  type Group,
  type GroupMemberships,
} from "../api/groups"
import {
  getScreeners,
  runScreenBatch,
  runScreen as runScreenApi,
  type ScreenerDescriptor,
  type FrequencyOption,
  type ScreenResult as ScreenResultRaw,
} from "../api/screening"
import { runAnalysis, type AnalysisResult } from "../api/analysis"
import KlineModal from "../components/chart/KlineModal.vue"
import KlineGridModal from "../components/chart/KlineGridModal.vue"
import { useResponsiveTable } from "../composables/useResponsiveTable"
import { useConditionBuilder } from "../composables/useConditionBuilder"
import { listInstruments, listInstrumentPage } from "../api/instruments"
import { fetchQuote } from "../api/quote"
import { useScreenPresets } from "../composables/useScreenPresets"
import ScreenPresetBar from "../components/screening/ScreenPresetBar.vue"

// Market selector: A 股 / 港股 / 美股
const MARKETS = [
  { value: "cn_stock", label: "A 股" },
  { value: "hk_stock", label: "港股" },
  { value: "us_stock", label: "美股" },
] as const
type MarketType = (typeof MARKETS)[number]["value"]
const market = ref<MarketType>("cn_stock")
const marketLabel = computed(() => MARKETS.find((m) => m.value === market.value)!.label)

// Kline modal state
const klineSymbol = ref("")
const klineName = ref("")
const showKlineModal = ref(false)

// Batch image-wall modal over the current screening results.
const showGridModal = ref(false)

const groups = ref<Group[]>([])
const groupSelection = ref<string>("all")
// A "持仓" (holdings) group, if present, is surfaced first in the dropdown.
const holdingGroup = computed(() => groups.value.find((g) => g.name === "持仓"))
const otherGroups = computed(() => groups.value.filter((g) => g.name !== "持仓"))
const screenScope = computed<{ group_ids: number[]; instrument_type?: string }>(() => {
  if (groupSelection.value === "all") return { group_ids: [], instrument_type: market.value }
  const id = Number(groupSelection.value)
  return { group_ids: Number.isNaN(id) ? [] : [id] }
})
const hasScope = computed(
  () => screenScope.value.instrument_type !== undefined || screenScope.value.group_ids.length > 0,
)

// Which result panel is shown: the screening table or the analysis quadrants.
const view = ref<"screen" | "analyze">("screen")
// Within "analyze" mode, which analysis tab is active.
const analysisTab = ref<"quadrant" | "momentum">("quadrant")
// Analysis strategy picker dropdown visibility.
const showAnalysisPicker = ref(false)

// Trend analysis (short/long quadrant scoring) over the current stock scope.
const analyzing = ref(false)
const analysisError = ref("")
const analysisRan = ref(false)
const analysisRows = ref<AnalysisResult[]>([])
const analysisSkipped = ref<string[]>([])

// Momentum analysis: slope×R² multi-period ranking.
interface MomentumRow {
  code: string
  name: string
  score: number
  tier: number
  signal: string
  raw_score: number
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
// Fixed four-quadrant layout (group order matches the backend classifier).
// short/long carry the 多 (bullish) / 空 (bearish) direction for coloring.
const ANALYSIS_GROUPS = [
  { group: 1, badge: "①", short: "多", long: "多", hint: "短期与长期趋势均向上" },
  { group: 2, badge: "②", short: "多", long: "空", hint: "短期向上、长期向下" },
  { group: 3, badge: "③", short: "空", long: "多", hint: "短期向下、长期向上" },
  { group: 4, badge: "④", short: "空", long: "空", hint: "短期与长期趋势均向下" },
]
// Sort the analysis rows by 短期/长期 score; default keeps backend order.
const analysisSortKey = ref<"short" | "long" | "">("")
const analysisSortDir = ref<"desc" | "asc">("desc")

function toggleAnalysisSort(key: "short" | "long") {
  if (analysisSortKey.value === key) {
    analysisSortDir.value = analysisSortDir.value === "desc" ? "asc" : "desc"
  } else {
    analysisSortKey.value = key
    analysisSortDir.value = "desc"
  }
}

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

function sortAnalysisRows(rows: AnalysisResult[]): AnalysisResult[] {
  const key = analysisSortKey.value
  if (!key) return rows
  const sign = analysisSortDir.value === "desc" ? 1 : -1
  const field = key === "short" ? "short_score" : "long_score"
  return [...rows].sort((a, b) => (b[field] - a[field]) * sign)
}

const analysisGroups = computed(() =>
  ANALYSIS_GROUPS.map((g) => ({
    ...g,
    rows: sortAnalysisRows(analysisRows.value.filter((r) => r.group === g.group)),
  })),
)

// Codes whose per-frequency indicator detail row is expanded.
const expandedCodes = ref<Set<string>>(new Set())

function toggleExpand(code: string) {
  const next = new Set(expandedCodes.value)
  if (next.has(code)) next.delete(code)
  else next.add(code)
  expandedCodes.value = next
}

function groupAllExpanded(rows: AnalysisResult[]): boolean {
  return rows.length > 0 && rows.every((r) => expandedCodes.value.has(r.code))
}

// Expand every row in a group at once, or collapse them if all are open.
function toggleGroupExpand(rows: AnalysisResult[]) {
  const next = new Set(expandedCodes.value)
  if (groupAllExpanded(rows)) {
    for (const r of rows) next.delete(r.code)
  } else {
    for (const r of rows) next.add(r.code)
  }
  expandedCodes.value = next
}

// Scope-size guard: analysis fans out one provider request per instrument, so a
// whole-market sweep (thousands of A 股) would burst the backend's rate limit.
// Only allow it for a curated group or a market small enough to stay under cap.
const ANALYSIS_MAX_UNITS = 1000
// Instrument count for the currently selected market (the 「全部」 scope size).
const marketCount = ref(0)
// group_id -> instrument_ids, used to size a single-group scope.
const memberships = ref<GroupMemberships>({})

const scopeUnitCount = computed(() => {
  if (groupSelection.value === "all") return marketCount.value
  const id = Number(groupSelection.value)
  if (Number.isNaN(id)) return 0
  return memberships.value[id]?.length ?? 0
})

const canAnalyze = computed(() => hasScope.value && scopeUnitCount.value <= ANALYSIS_MAX_UNITS)
// True when a scope is selected but too large to analyse — drives the hint.
const analysisOverLimit = computed(() => hasScope.value && !canAnalyze.value)

const screeners = ref<ScreenerDescriptor[]>([])
const frequencies = ref<FrequencyOption[]>([])
const showDialog = ref(false)
const loading = ref(false)
const configError = ref("")
const error = ref("")

// Shared condition builder (see composables/useConditionBuilder).
const {
  conditions,
  nextId,
  screenerParams,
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
} = useScreenPresets("stock", screeners, frequencies, nextId)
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

// Results
interface ScoreRow {
  code: string
  name: string
  scores: Record<string, number>
  // Latest quote, only populated when listing without screening conditions.
  changePct?: number | null
  price?: number | null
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
// Adaptive table layout: fill the screen when few columns, else pin the code
// column and horizontally scroll the score grid (thresholds per viewport tier).
const { tableClass, firstColHeadClass, firstColCellClass, cellPadClass } = useResponsiveTable(
  computed(() => leafColumns.value.length),
)
const groupStartKeys = computed(
  () => new Set(columnGroups.value.map((g) => g.leaves[0]?.key).filter(Boolean)),
)
const rows = ref<ScoreRow[]>([])
const hasRun = ref(false)
// True after a run with no screening conditions: the table lists the scope's
// instruments with their latest 涨跌幅/价格 instead of a score grid.
const quoteMode = computed(() => hasRun.value && columnGroups.value.length === 0)
const wallItems = computed(() =>
  sortedRows.value.map((r) => ({ code: r.code, name: r.name })),
)
const batch = ref<{ list: ScoreRow[]; index: number } | null>(null)
const batchCurrent = computed(() => (batch.value ? batch.value.list[batch.value.index] : null))
function batchPrev(): void {
  if (batch.value && batch.value.index > 0) batch.value.index--
}
function batchNext(): void {
  if (batch.value && batch.value.index < batch.value.list.length - 1) batch.value.index++
}
function openKline(code: string, name: string): void {
  const list = sortedRows.value
  const index = list.findIndex((r) => r.code === code)
  if (list.length === 0 || index < 0) {
    klineSymbol.value = code
    klineName.value = name
    showKlineModal.value = true
    return
  }
  batch.value = { list, index }
}
const loadingKeys = ref<string[]>([])
const sortKey = ref<string>("")
const sortDir = ref<"desc" | "asc">("desc")

const sortedRows = computed<ScoreRow[]>(() => {
  const key = sortKey.value
  if (!key) return rows.value
  const sign = sortDir.value === "desc" ? 1 : -1
  // Quote columns (涨跌幅/价格) sort by their own row fields, not the score grid.
  if (key === "__chg" || key === "__price") {
    const pick = (r: ScoreRow) => (key === "__chg" ? r.changePct : r.price)
    return [...rows.value].sort((a, b) => {
      const av = pick(a)
      const bv = pick(b)
      if (av == null) return bv == null ? 0 : 1
      if (bv == null) return -1
      return (bv - av) * sign
    })
  }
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

const canRun = computed(
  () =>
    hasScope.value &&
    (conditions.value.length === 0 || conditions.value.every((c) => c.periods.length > 0)) &&
    !loading.value,
)

async function loadGroups() {
  try {
    const [groupList, page, mem] = await Promise.all([
      listGroups(market.value),
      listInstrumentPage({ type: market.value, page_size: 1 }),
      listMemberships(),
    ])
    groups.value = groupList
    const tc = page.type_counts.find((c) => c.type === market.value)
    marketCount.value = tc?.count ?? page.total
    memberships.value = mem
    const holding = groupList.find((g) => g.name === "持仓")
    groupSelection.value = holding ? String(holding.id) : "all"
  } catch {
    // Groups may not exist for this market yet — not fatal.
    groups.value = []
    groupSelection.value = "all"
    marketCount.value = 0
    memberships.value = {}
  }
}

onMounted(async () => {
  try {
    const [, catalog] = await Promise.all([loadGroups(), getScreeners()])
    screeners.value = catalog.screeners
    frequencies.value = catalog.frequencies
    await loadPresets()
  } catch {
    configError.value = "加载筛选配置失败"
  }
})

// When the market changes, reload groups and reset screening results.
watch(market, async () => {
  rows.value = []
  columnGroups.value = []
  hasRun.value = false
  error.value = ""
  await loadGroups()
})

// Any scope change (market or group selection) invalidates a displayed
// analysis. screenScope derives from both, so one watcher covers both paths and
// fires exactly once per real change.
watch(screenScope, () => {
  resetAnalysis()
})

// Clear all analysis/momentum state and return to the screening view.
function resetAnalysis() {
  view.value = "screen"
  showAnalysisPicker.value = false
  analyzing.value = false
  analysisRan.value = false
  analysisRows.value = []
  analysisSkipped.value = []
  analysisError.value = ""
  analysisSortKey.value = ""
  analysisSortDir.value = "desc"
  momentumRows.value = []
  momentumSkipped.value = []
  momentumError.value = ""
  momentumSortKey.value = "score"
  momentumSortDir.value = "desc"
  expandedCodes.value = new Set()
}

function openDialog() {
  error.value = ""
  showDialog.value = true
}

// Fetch the latest quote for every listed row in chunks (keeps each GET's
// query string bounded) and fold 涨跌幅/价格 back onto the matching rows.
async function loadQuotes() {
  const codes = rows.value.map((r) => r.code)
  if (codes.length === 0) return
  // Skip quote enrichment for large universes (>500): the parallel fan-out would
  // burst against the provider's rate limit for little benefit.
  if (codes.length > 500) return
  const byCode = new Map(rows.value.map((r) => [r.code, r]))
  const CHUNK = 100
  const slices: string[][] = []
  for (let i = 0; i < codes.length; i += CHUNK) slices.push(codes.slice(i, i + CHUNK))
  // Fetch chunks with a bounded number of in-flight requests so the fan-out
  // never bursts past the provider's rate limit; fold results in as each lands.
  let cursor = 0
  const worker = async () => {
    while (cursor < slices.length) {
      const slice = slices[cursor++]
      try {
        const { quotes } = await fetchQuote(slice, market.value)
        for (const [code, snap] of Object.entries(quotes)) {
          const row = byCode.get(code)
          if (row) {
            row.changePct = snap.change_pct
            row.price = snap.price
          }
        }
        // Reassign to trigger reactivity as each chunk lands.
        rows.value = [...rows.value]
      } catch {
        // Best-effort: leave un-fetched rows without a quote.
      }
    }
  }
  const MAX_CONCURRENT = 4
  await Promise.all(Array.from({ length: Math.min(MAX_CONCURRENT, slices.length) }, worker))
}

async function run() {
  if (!canRun.value) return
  loading.value = true
  error.value = ""
  const byCode = new Map<string, ScoreRow>()
  rows.value = []
  columnGroups.value = []
  loadingKeys.value = []
  hasRun.value = true
  showDialog.value = false
  sortKey.value = ""
  sortDir.value = "desc"

  // No conditions: just list instruments in scope without screening.
  if (conditions.value.length === 0) {
    try {
      let instruments: { code: string; name: string }[]
      const groupId = Number(groupSelection.value)
      if (groupSelection.value !== "all" && !Number.isNaN(groupId)) {
        instruments = await listGroupInstruments(groupId)
      } else {
        instruments = await listInstruments(market.value)
      }
      rows.value = instruments.map((i) => ({ code: i.code, name: i.name, scores: {} }))
      // Enrich with the latest 涨跌幅/价格 snapshot (best-effort; chunked so a
      // large universe doesn't blow the query-string length).
      await loadQuotes()
    } catch {
      error.value = "加载标的列表失败"
    } finally {
      loading.value = false
    }
    return
  }

  // Build column layout from conditions.
  const allLeaves: LeafColumn[] = []
  for (const cond of conditions.value) {
    const grp: ColumnGroup = {
      screener: cond.screener,
      label: screeners.value.find((s) => s.name === cond.screener)?.label ?? cond.screener,
      leaves: [],
    }
    for (const p of cond.periods) {
      const key = `${cond.screener}:${p.id}`
      const freqLabel = frequencies.value.find((f) => f.value === p.freq)?.label ?? p.freq
      // Append enum param values to the leaf label so columns like "MA20 日线" / "MA60 日线" are distinguishable.
      const enumParts = screenerParams(cond.screener)
        .filter((sp) => sp.type === "enum" && p.params[sp.name] != null)
        .map((sp) => {
          const opt = sp.options?.find((o) => o.value === p.params[sp.name])
          return opt?.label ?? String(p.params[sp.name])
        })
      const label = enumParts.length ? `${enumParts.join(" ")} ${freqLabel}` : freqLabel
      grp.leaves.push({ key, screener: cond.screener, freq: p.freq, label })
      allLeaves.push(grp.leaves[grp.leaves.length - 1])
    }
    columnGroups.value.push(grp)
  }
  loadingKeys.value = allLeaves.map((l) => l.key)

  function mergeScores(leaf: LeafColumn, results: { code: string; name: string; score: number }[]) {
    for (const r of results) {
      let row = byCode.get(r.code)
      if (!row) {
        row = { code: r.code, name: r.name, scores: {} }
        byCode.set(r.code, row)
      }
      row.scores[leaf.key] = r.score
    }
    rows.value = [...byCode.values()]
  }

  // Build one batch request for all condition × period columns. The server
  // resolves the scope once and fetches each frequency once, sharing the frames
  // across every job — far faster than firing one request per column.
  const jobs = conditions.value.flatMap((cond) =>
    cond.periods.map((p) => {
      const cleanedParams: Record<string, unknown> = {}
      for (const [k, v] of Object.entries(p.params)) {
        if (v === "" || v === null || v === undefined) continue
        cleanedParams[k] = v
      }
      return {
        key: `${cond.screener}:${p.id}`,
        screener: cond.screener,
        frequency: p.freq,
        params: cleanedParams,
      }
    }),
  )

  try {
    const { items } = await runScreenBatch({ ...screenScope.value, jobs })
    for (const item of items) {
      const leaf = allLeaves.find((l) => l.key === item.key)
      if (!leaf) continue
      if (item.run) {
        mergeScores(leaf, item.run.results)
      } else if (item.error) {
        error.value = error.value || item.error || "部分筛选失败"
      }
    }
  } catch (e: unknown) {
    const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
    error.value = detail || "筛选失败"
  } finally {
    loadingKeys.value = []
    loading.value = false
  }
}

async function analyze() {
  if (!canAnalyze.value || analyzing.value) return
  // Close the strategy picker.
  showAnalysisPicker.value = false
  analyzing.value = true
  view.value = "analyze"
  analysisRan.value = true
  expandedCodes.value = new Set()

  const scope = { ...screenScope.value }
  const tab = analysisTab.value

  if (tab === "quadrant") {
    analysisError.value = ""
    analysisSortKey.value = ""
    analysisSortDir.value = "desc"
    try {
      const res = await runAnalysis(scope)
      analysisRows.value = res.results
      analysisSkipped.value = res.skipped
    } catch (e: unknown) {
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
      const res = await runScreenApi({
        ...scope,
        screener: "momentum",
        frequency: "1d",
        params: {},
      })
      momentumRows.value = res.results.map((r: ScreenResultRaw) => ({
        code: r.code,
        name: r.name,
        score: r.score,
        tier: (r.snapshot.tier as number) ?? 0,
        signal: (r.snapshot.signal as string) ?? "weak",
        raw_score: (r.snapshot.raw_score as number) ?? 0,
        momentum_20d: (r.snapshot.momentum_20d as number | null) ?? null,
        momentum_40d: (r.snapshot.momentum_40d as number | null) ?? null,
        momentum_60d: (r.snapshot.momentum_60d as number | null) ?? null,
        momentum_126d: (r.snapshot.momentum_126d as number | null) ?? null,
        return_126d: (r.snapshot.return_126d as number | null) ?? null,
      }))
      momentumSkipped.value = res.skipped
    } catch (e: unknown) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      momentumError.value = detail || "动量分析失败"
      momentumRows.value = []
      momentumSkipped.value = []
    }
  }

  analyzing.value = false
}

function pickAnalysis(tab: "quadrant" | "momentum") {
  showAnalysisPicker.value = false
  analysisTab.value = tab
  analyze()
}

function formatScore(v: number): string {
  return Number.isInteger(v) ? String(v) : v.toFixed(2)
}

function formatPct(v: number): string {
  // The server reports change_pct as a fraction (0.05 = 5%); scale to percent.
  const pct = v * 100
  return `${pct > 0 ? "+" : ""}${pct.toFixed(2)}%`
}

function formatPrice(v: number): string {
  return v.toFixed(v >= 100 ? 2 : 3)
}

function scoreColor(v: number): string {
  if (v > 0) return "text-red-600"
  if (v < 0) return "text-green-600"
  return "text-gray-900"
}

// 多 (bullish) shows red, 空 (bearish) shows green — matches score coloring.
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
</script>

<template>
  <div>
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-wrap items-center gap-2">
        <select
          v-model="market"
          class="rounded-md border border-gray-300 px-2.5 py-1.5 text-sm font-medium text-gray-700 focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
        >
          <option v-for="m in MARKETS" :key="m.value" :value="m.value">{{ m.label }}</option>
        </select>
        <button
          type="button"
          @click="openDialog"
          class="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md bg-blue-600 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-blue-700"
        >
          <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M3 4h18M6 12h12M10 20h4" />
          </svg>
          筛选
        </button>
        <div class="relative">
          <button
            type="button"
            :disabled="!canAnalyze || analyzing"
            :title="analysisOverLimit ? `当前范围 ${scopeUnitCount} 只，超过 ${ANALYSIS_MAX_UNITS} 上限，请选择分组或缩小范围` : ''"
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
          v-if="view === 'screen' && hasRun && rows.length"
          type="button"
          @click="showGridModal = true"
          class="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md border border-gray-300 bg-white px-3 py-1.5 text-sm font-medium text-gray-700 transition hover:bg-gray-50"
        >
          <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M4 5h6v6H4zM14 5h6v6h-6zM4 15h6v4H4zM14 15h6v4h-6z" />
          </svg>
          图片墙
        </button>
        <span v-if="analysisOverLimit" class="text-xs text-gray-400">
          范围 {{ scopeUnitCount }} 只 &gt; {{ ANALYSIS_MAX_UNITS }}，请选择分组或缩小范围后再分析
        </span>
      </div>
      <span v-if="view === 'screen' && hasRun" class="text-sm text-gray-500">
        命中 <strong class="text-gray-900">{{ rows.length }}</strong> 只
        <template v-if="!quoteMode"> · {{ leafColumns.length }} 个周期</template>
        <template v-if="loadingKeys.length"> · 加载中…</template>
      </span>
      <span v-else-if="view === 'analyze' && analysisRan" class="text-sm text-gray-500">
        <template v-if="analysisTab === 'quadrant'">
          分析 <strong class="text-gray-900">{{ analysisRows.length }}</strong> 只
        </template>
        <template v-else>
          动量 <strong class="text-gray-900">{{ momentumRows.length }}</strong> 只
        </template>
      </span>
    </div>

    <p v-if="configError" class="mt-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ configError }}
    </p>
    <p v-else-if="error && hasRun" class="mt-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ error }}
    </p>

    <section v-if="view === 'screen'" class="mt-4 overflow-x-auto rounded-xl border border-gray-200 bg-white shadow-sm">
      <table v-if="hasRun" class="w-full text-left text-sm" :class="[tableClass, cellPadClass]">
        <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500">
          <tr>
            <th class="whitespace-nowrap px-2 py-3 font-medium sm:px-4" :class="firstColHeadClass" rowspan="2">
              <span class="hidden sm:inline">代码</span><span class="sm:hidden">代码/名称</span>
            </th>
            <th class="hidden px-4 py-3 font-medium sm:table-cell" rowspan="2">名称</th>
            <template v-if="quoteMode">
              <th class="px-2 py-3 text-right font-medium sm:px-4" rowspan="2">
                <button
                  type="button"
                  @click="toggleSort('__chg')"
                  class="inline-flex items-center gap-1 uppercase hover:text-gray-700"
                >
                  涨跌幅
                  <span v-if="sortKey === '__chg'" class="text-gray-400">{{ sortDir === "desc" ? "↓" : "↑" }}</span>
                </button>
              </th>
              <th class="px-2 py-3 text-right font-medium sm:px-4" rowspan="2">
                <button
                  type="button"
                  @click="toggleSort('__price')"
                  class="inline-flex items-center gap-1 uppercase hover:text-gray-700"
                >
                  价格
                  <span v-if="sortKey === '__price'" class="text-gray-400">{{ sortDir === "desc" ? "↓" : "↑" }}</span>
                </button>
              </th>
            </template>
            <th
              v-for="grp in columnGroups"
              :key="grp.screener"
              class="border-l px-2 py-2 text-center font-medium sm:px-4"
              :class="groupStartKeys.has(grp.leaves[0]?.key) ? 'border-l-gray-200' : ''"
              :colspan="grp.leaves.length"
            >
              {{ grp.label }}
            </th>
          </tr>
          <tr>
            <template v-for="grp in columnGroups" :key="grp.screener + '-leaves'">
              <th
                v-for="leaf in grp.leaves"
                :key="leaf.key"
                class="border-l border-l-gray-100 px-2 py-2 font-medium sm:px-4"
              >
                <button
                  type="button"
                  @click="toggleSort(leaf.key)"
                  class="inline-flex items-center gap-1 uppercase hover:text-gray-700"
                >
                  {{ leaf.label }}
                  <span v-if="sortKey === leaf.key" class="text-gray-400">
                    {{ sortDir === "desc" ? "↓" : "↑" }}
                  </span>
                  <span v-if="loadingKeys.includes(leaf.key)" class="ml-1 text-gray-300">…</span>
                </button>
              </th>
            </template>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in sortedRows" :key="row.code" class="border-b border-gray-100">
            <td class="px-2 py-2 font-mono text-gray-900 sm:px-4" :class="firstColCellClass">
              <span class="block text-xs leading-tight text-gray-400 sm:hidden">
                <button type="button" class="text-blue-600 hover:underline" @click="openKline(row.code, row.name)">{{ row.name }}</button>
              </span>
              {{ row.code }}
            </td>
            <td class="hidden px-4 py-2 sm:table-cell">
              <button type="button" class="text-blue-600 hover:text-blue-800 hover:underline" @click="openKline(row.code, row.name)">{{ row.name }}</button>
            </td>
            <template v-if="quoteMode">
              <td class="px-2 py-2 text-right font-medium sm:px-4">
                <span v-if="row.changePct != null" :class="scoreColor(row.changePct)">{{ formatPct(row.changePct) }}</span>
                <span v-else class="text-gray-300">—</span>
              </td>
              <td class="px-2 py-2 text-right tabular-nums text-gray-900 sm:px-4">
                <span v-if="row.price != null">{{ formatPrice(row.price) }}</span>
                <span v-else class="text-gray-300">—</span>
              </td>
            </template>
            <template v-for="leaf in leafColumns" :key="leaf.key">
              <td class="px-2 py-2 text-center text-gray-900 sm:px-4 sm:text-left" :class="groupStartKeys.has(leaf.key) ? 'border-l border-l-gray-200' : ''">
                <span v-if="row.scores[leaf.key] !== undefined" :class="scoreColor(row.scores[leaf.key])" class="font-medium">
                  {{ formatScore(row.scores[leaf.key]) }}
                </span>
                <span v-else-if="loadingKeys.includes(leaf.key)" class="text-gray-300">…</span>
                <span v-else class="text-gray-300">—</span>
              </td>
            </template>
          </tr>
          <tr v-if="!rows.length">
            <td
              :colspan="999"
              class="px-4 py-10 text-center text-sm text-gray-400"
            >
              {{ loadingKeys.length ? "加载中…" : "没有命中的标的。" }}
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else class="px-4 py-10 text-center text-sm text-gray-400">
        点击「筛选」选择指标与周期，运行后在此查看结果。
      </p>
    </section>

    <!-- Analysis views (tabbed) -->
    <section v-else-if="view === 'analyze'" class="mt-4 space-y-4">
      <template v-if="analysisRan && !analyzing">
        <!-- Analysis sub-tabs -->
        <div class="flex gap-1 border-b border-gray-200">
          <button
            type="button"
            @click="analysisTab = 'quadrant'"
            class="px-4 py-2 text-sm font-medium transition"
            :class="analysisTab === 'quadrant' ? 'border-b-2 border-blue-600 text-blue-600' : 'text-gray-500 hover:text-gray-700'"
          >
            趋势象限
          </button>
          <button
            type="button"
            @click="analysisTab = 'momentum'"
            class="px-4 py-2 text-sm font-medium transition"
            :class="analysisTab === 'momentum' ? 'border-b-2 border-blue-600 text-blue-600' : 'text-gray-500 hover:text-gray-700'"
          >
            动量排名
          </button>
        </div>

        <!-- Error messages -->
        <p v-if="analysisTab === 'quadrant' && analysisError" class="rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
          {{ analysisError }}
        </p>
        <p v-if="analysisTab === 'momentum' && momentumError" class="rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
          {{ momentumError }}
        </p>

        <!-- Quadrant tab -->
        <template v-if="analysisTab === 'quadrant'">
          <div
            v-for="g in analysisGroups"
            :key="g.group"
            class="overflow-hidden rounded-xl border border-gray-200 bg-white shadow-sm"
          >
            <header class="flex items-center justify-between border-b border-gray-100 bg-gray-50 px-4 py-2.5">
              <h3 class="flex items-center gap-1 text-lg font-bold">
                <span class="mr-1 text-gray-400">{{ g.badge }}</span>
                <span class="text-gray-500">短</span><span :class="dirColor(g.short)">{{ g.short }}</span>
                <span class="ml-1 text-gray-500">长</span><span :class="dirColor(g.long)">{{ g.long }}</span>
              </h3>
              <div class="flex items-baseline gap-3">
                <span class="text-xs text-gray-400">{{ g.hint }} · {{ g.rows.length }} 只</span>
                <button
                  v-if="g.rows.length"
                  type="button"
                  @click="toggleGroupExpand(g.rows)"
                  class="text-xs font-medium text-blue-600 hover:text-blue-700"
                >
                  {{ groupAllExpanded(g.rows) ? "全部收起" : "全部展开" }}
                </button>
              </div>
            </header>
            <table v-if="g.rows.length" class="w-full min-w-[480px] text-left text-sm">
              <thead class="border-b border-gray-200 text-xs uppercase text-gray-500">
                <tr>
                  <th class="px-4 py-2 font-medium">代码</th>
                  <th class="px-4 py-2 font-medium">名称</th>
                  <th class="px-4 py-2 font-medium">
                    <button
                      type="button"
                      @click="toggleAnalysisSort('short')"
                      class="inline-flex items-center gap-1 uppercase hover:text-gray-700"
                    >
                      短期
                      <span v-if="analysisSortKey === 'short'" class="text-gray-400">
                        {{ analysisSortDir === "desc" ? "\u2193" : "\u2191" }}
                      </span>
                    </button>
                  </th>
                  <th class="px-4 py-2 font-medium">
                    <button
                      type="button"
                      @click="toggleAnalysisSort('long')"
                      class="inline-flex items-center gap-1 uppercase hover:text-gray-700"
                    >
                      长期
                      <span v-if="analysisSortKey === 'long'" class="text-gray-400">
                        {{ analysisSortDir === "desc" ? "\u2193" : "\u2191" }}
                      </span>
                    </button>
                  </th>
                  <th class="px-4 py-2 font-medium text-right">详情</th>
                </tr>
              </thead>
              <tbody>
                <template v-for="row in g.rows" :key="row.code">
                  <tr class="border-b border-gray-100 last:border-0">
                    <td class="px-4 py-2 font-mono text-gray-900">{{ row.code }}</td>
                    <td class="px-4 py-2">
                      <button type="button" class="text-blue-600 hover:text-blue-800 hover:underline" @click="openKline(row.code, row.name)">{{ row.name }}</button>
                    </td>
                    <td class="px-4 py-2 font-medium" :class="scoreColor(row.short_score)">
                      {{ formatScore(row.short_score) }}
                    </td>
                    <td class="px-4 py-2 font-medium" :class="scoreColor(row.long_score)">
                      {{ formatScore(row.long_score) }}
                    </td>
                    <td class="px-4 py-2 text-right">
                      <button
                        type="button"
                        @click="toggleExpand(row.code)"
                        class="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs text-blue-600 hover:bg-blue-50"
                      >
                        {{ expandedCodes.has(row.code) ? "收起" : "展开" }}
                        <svg
                          class="h-3.5 w-3.5 transition-transform"
                          :class="expandedCodes.has(row.code) ? 'rotate-180' : ''"
                          fill="none"
                          viewBox="0 0 24 24"
                          stroke="currentColor"
                          stroke-width="2"
                        >
                          <path stroke-linecap="round" stroke-linejoin="round" d="M6 9l6 6 6-6" />
                        </svg>
                      </button>
                    </td>
                  </tr>
                  <tr v-if="expandedCodes.has(row.code)" class="border-b border-gray-100 bg-gray-50/60 last:border-0">
                    <td colspan="5" class="px-4 py-3">
                      <div class="overflow-x-auto">
                        <table class="min-w-[360px] text-left text-xs">
                          <thead class="text-gray-400">
                            <tr>
                              <th class="py-1 pr-6 font-medium">周期</th>
                              <th class="py-1 pr-6 font-medium">MA20 角度</th>
                              <th class="py-1 font-medium">MA60 角度</th>
                            </tr>
                          </thead>
                          <tbody class="text-gray-700">
                            <tr>
                              <td class="py-1 pr-6">120分钟 (权重 0.3)</td>
                              <td class="py-1 pr-6 font-medium" :class="scoreColor(row.snapshot.intraday.ma20)">
                                {{ formatScore(row.snapshot.intraday.ma20) }}°
                              </td>
                              <td class="py-1 font-medium" :class="scoreColor(row.snapshot.intraday.ma60)">
                                {{ formatScore(row.snapshot.intraday.ma60) }}°
                              </td>
                            </tr>
                            <tr>
                              <td class="py-1 pr-6">日线 (权重 0.7)</td>
                              <td class="py-1 pr-6 font-medium" :class="scoreColor(row.snapshot.daily.ma20)">
                                {{ formatScore(row.snapshot.daily.ma20) }}°
                              </td>
                              <td class="py-1 font-medium" :class="scoreColor(row.snapshot.daily.ma60)">
                                {{ formatScore(row.snapshot.daily.ma60) }}°
                              </td>
                            </tr>
                          </tbody>
                        </table>
                      </div>
                    </td>
                  </tr>
                </template>
              </tbody>
            </table>
            <p v-else class="px-4 py-4 text-center text-xs text-gray-300">暂无</p>
          </div>
          <p v-if="analysisSkipped.length" class="text-xs text-gray-400">
            {{ analysisSkipped.length }} 只因历史数据不足未参与分析：{{ analysisSkipped.join("、") }}
          </p>
        </template>

        <!-- Momentum tab -->
        <template v-if="analysisTab === 'momentum'">
          <div class="overflow-hidden rounded-xl border border-gray-200 bg-white shadow-sm">
            <table v-if="momentumRows.length" class="w-full text-left text-sm">
              <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500">
                <tr>
                  <th class="px-4 py-2.5 font-medium">代码</th>
                  <th class="px-4 py-2.5 font-medium">名称</th>
                  <th class="px-4 py-2.5 font-medium">
                    <button type="button" @click="toggleMomentumSort('score')" class="inline-flex items-center gap-1 hover:text-gray-700">
                      排名分
                      <span v-if="momentumSortKey === 'score'" class="text-gray-400">{{ momentumSortDir === "desc" ? "\u2193" : "\u2191" }}</span>
                    </button>
                  </th>
                  <th class="px-4 py-2.5 font-medium">
                    <button type="button" @click="toggleMomentumSort('tier')" class="inline-flex items-center gap-1 hover:text-gray-700">
                      档位
                      <span v-if="momentumSortKey === 'tier'" class="text-gray-400">{{ momentumSortDir === "desc" ? "\u2193" : "\u2191" }}</span>
                    </button>
                  </th>
                  <th class="px-4 py-2.5 font-medium text-center">信号</th>
                  <th class="border-l border-gray-200 px-4 py-2.5 font-medium">
                    <button type="button" @click="toggleMomentumSort('momentum_20d')" class="inline-flex items-center gap-1 hover:text-gray-700">
                      20日
                      <span v-if="momentumSortKey === 'momentum_20d'" class="text-gray-400">{{ momentumSortDir === "desc" ? "\u2193" : "\u2191" }}</span>
                    </button>
                  </th>
                  <th class="px-4 py-2.5 font-medium">
                    <button type="button" @click="toggleMomentumSort('momentum_40d')" class="inline-flex items-center gap-1 hover:text-gray-700">
                      40日
                      <span v-if="momentumSortKey === 'momentum_40d'" class="text-gray-400">{{ momentumSortDir === "desc" ? "\u2193" : "\u2191" }}</span>
                    </button>
                  </th>
                  <th class="px-4 py-2.5 font-medium">
                    <button type="button" @click="toggleMomentumSort('momentum_60d')" class="inline-flex items-center gap-1 hover:text-gray-700">
                      60日
                      <span v-if="momentumSortKey === 'momentum_60d'" class="text-gray-400">{{ momentumSortDir === "desc" ? "\u2193" : "\u2191" }}</span>
                    </button>
                  </th>
                  <th class="px-4 py-2.5 font-medium">
                    <button type="button" @click="toggleMomentumSort('momentum_126d')" class="inline-flex items-center gap-1 hover:text-gray-700">
                      126日
                      <span v-if="momentumSortKey === 'momentum_126d'" class="text-gray-400">{{ momentumSortDir === "desc" ? "\u2193" : "\u2191" }}</span>
                    </button>
                  </th>
                  <th class="border-l border-gray-200 px-4 py-2.5 font-medium">
                    <button type="button" @click="toggleMomentumSort('return_126d')" class="inline-flex items-center gap-1 hover:text-gray-700">
                      半年涨幅
                      <span v-if="momentumSortKey === 'return_126d'" class="text-gray-400">{{ momentumSortDir === "desc" ? "\u2193" : "\u2191" }}</span>
                    </button>
                  </th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in sortedMomentumRows" :key="row.code" class="border-b border-gray-100 last:border-0">
                  <td class="px-4 py-2 font-mono text-gray-900">{{ row.code }}</td>
                  <td class="px-4 py-2">
                    <button type="button" class="text-blue-600 hover:text-blue-800 hover:underline" @click="openKline(row.code, row.name)">{{ row.name }}</button>
                  </td>
                  <td class="px-4 py-2 font-medium" :class="scoreColor(row.score)">
                    {{ row.score.toFixed(2) }}
                  </td>
                  <td class="px-4 py-2" :class="tierColor(row.tier)">
                    {{ row.tier }}
                  </td>
                  <td class="px-4 py-2 text-center">
                    <span v-if="row.signal === 'strong'" class="inline-block rounded-full bg-red-50 px-2 py-0.5 text-xs font-medium text-red-600">强势</span>
                    <span v-else-if="row.signal === 'bullish'" class="inline-block rounded-full bg-orange-50 px-2 py-0.5 text-xs font-medium text-orange-600">偏多</span>
                    <span v-else-if="row.signal === 'bearish'" class="inline-block rounded-full bg-blue-50 px-2 py-0.5 text-xs font-medium text-blue-600">偏空</span>
                    <span v-else class="inline-block rounded-full bg-green-50 px-2 py-0.5 text-xs font-medium text-green-600">弱势</span>
                  </td>
                  <td class="border-l border-gray-200 px-4 py-2 font-medium" :class="row.momentum_20d != null ? scoreColor(row.momentum_20d) : ''">
                    {{ formatMomentum(row.momentum_20d) }}
                  </td>
                  <td class="px-4 py-2 font-medium" :class="row.momentum_40d != null ? scoreColor(row.momentum_40d) : ''">
                    {{ formatMomentum(row.momentum_40d) }}
                  </td>
                  <td class="px-4 py-2 font-medium" :class="row.momentum_60d != null ? scoreColor(row.momentum_60d) : ''">
                    {{ formatMomentum(row.momentum_60d) }}
                  </td>
                  <td class="px-4 py-2 font-medium" :class="row.momentum_126d != null ? scoreColor(row.momentum_126d) : ''">
                    {{ formatMomentum(row.momentum_126d) }}
                  </td>
                  <td class="border-l border-gray-200 px-4 py-2 font-medium" :class="row.return_126d != null ? scoreColor(row.return_126d) : ''">
                    {{ row.return_126d != null ? row.return_126d.toFixed(2) + "%" : "—" }}
                  </td>
                </tr>
              </tbody>
            </table>
            <p v-else class="px-4 py-10 text-center text-sm text-gray-400">暂无动量数据</p>
          </div>
          <p v-if="momentumSkipped.length" class="text-xs text-gray-400">
            {{ momentumSkipped.length }} 只因历史数据不足未参与分析：{{ momentumSkipped.join("、") }}
          </p>
        </template>
      </template>
      <p v-else class="rounded-xl border border-gray-200 bg-white px-4 py-10 text-center text-sm text-gray-400 shadow-sm">
        {{ analyzing ? "分析中…" : "点击「分析」按当前范围计算短期 / 长期趋势。" }}
      </p>
    </section>

    <!-- Filter dialog -->
    <div
      v-if="showDialog"
      class="fixed inset-0 z-40 flex items-start justify-center overflow-y-auto bg-black/40 p-4 sm:items-center"
      @click.self="showDialog = false"
    >
      <div class="w-full max-w-lg rounded-xl bg-white shadow-xl sm:max-w-2xl lg:max-w-3xl">
        <header class="flex items-center justify-between border-b border-gray-100 px-5 py-3">
          <h2 class="text-base font-semibold text-gray-900">{{ marketLabel }}筛选</h2>
          <button
            type="button"
            class="rounded-md p-1 text-gray-400 hover:bg-gray-100 hover:text-gray-600"
            @click="showDialog = false"
          >
            <svg class="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
            </svg>
          </button>
        </header>

        <div class="max-h-[70vh] space-y-6 overflow-y-auto px-5 py-4">
          <!-- A-stock groups -->
          <div>
            <h3 class="text-sm font-semibold text-gray-700">{{ marketLabel }}分组</h3>
            <p v-if="groups.length === 0" class="mt-2 text-sm text-gray-400">
              暂无{{ marketLabel }}分组，请先创建分组并添加标的。
            </p>
            <select
              v-else
              v-model="groupSelection"
              class="mt-2 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
            >
              <option v-if="holdingGroup" :value="String(holdingGroup.id)">
                {{ holdingGroup.name }}
              </option>
              <option value="all">全部分组</option>
              <option v-for="g in otherGroups" :key="g.id" :value="String(g.id)">
                {{ g.name }}
              </option>
            </select>
          </div>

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
                    :disabled="conditions.length === 1"
                    class="rounded-md p-1 text-gray-400 transition hover:bg-gray-200 hover:text-gray-600 disabled:cursor-not-allowed disabled:opacity-40"
                    title="删除指标"
                  >
                    <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
                    </svg>
                  </button>
                </div>

                <!-- Period rows, each with its own range -->
                <div class="space-y-1.5 pl-5">
                  <div
                    v-for="p in cond.periods"
                    :key="p.id"
                    class="flex flex-wrap items-center gap-x-3 gap-y-2 px-1 py-1.5 sm:flex-nowrap"
                  >
                    <select
                      v-model="p.freq"
                      class="shrink-0 rounded-md border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
                    >
                      <option v-for="f in frequencies" :key="f.value" :value="f.value">
                        {{ f.label }}
                      </option>
                    </select>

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
  </div>

  <!-- Kline Modal -->
  <KlineModal
    v-if="batchCurrent && batch"
    :key="batchCurrent.code"
    :symbol="batchCurrent.code"
    :name="batchCurrent.name"
    :position="batch.list.length > 1 ? `${batch.index + 1} / ${batch.list.length}` : ''"
    :has-prev="batch.index > 0"
    :has-next="batch.index < batch.list.length - 1"
    @close="batch = null"
    @prev="batchPrev"
    @next="batchNext"
  />
  <KlineModal
    v-else-if="showKlineModal"
    :symbol="klineSymbol"
    :name="klineName"
    @close="showKlineModal = false"
  />

  <!-- Batch image wall -->
  <KlineGridModal
    v-if="showGridModal"
    :title="`${marketLabel}筛选结果`"
    :items="wallItems"
    @close="showGridModal = false"
  />
</template>
