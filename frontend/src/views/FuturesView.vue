<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import { listInstruments, type Instrument } from "../api/instruments"
import { listGroups, listGroupInstruments, type Group } from "../api/groups"
import {
  getScreeners,
  runScreen,
  runScreenBatch,
  type ScreenerDescriptor,
  type FrequencyOption,
  type ScreenResult as ScreenResultRaw,
} from "../api/screening"
import { runAnalysis, type AnalysisResult } from "../api/analysis"
import { classifyFutures, classifyLabel, classifyColor, futuresMarket } from "../utils/futures"
import KlineModal from "../components/chart/KlineModal.vue"
import KlineGridModal from "../components/chart/KlineGridModal.vue"
import BatchGroupAssignBar from "../components/screening/BatchGroupAssignBar.vue"
import { useResponsiveTable } from "../composables/useResponsiveTable"
import { useConditionBuilder } from "../composables/useConditionBuilder"
import { useViewportTier } from "../composables/useViewportTier"
import { useRowSelection } from "../composables/useRowSelection"
import { useLiveQuoteToggle } from "../composables/useLiveQuoteToggle"
import { useLiveQuoteRefetch } from "../composables/useLiveQuoteRefetch"
import { useLiveQuotes } from "../composables/useLiveQuotes"
import { useQuoteSortGuard } from "../composables/useQuoteSortGuard"
import { percentBColorClass } from "../utils/percentB"
import { andFilterLeafHits, type LeafOutcome } from "../utils/screenRows"
import {
  compareScreenScores,
  defaultScreenSortDirection,
  displayScreenScore,
  effectiveScreenParams,
  screenColumnLabel,
  screenSecondaryValue,
} from "../utils/screenScore"
import { useScreenPresets } from "../composables/useScreenPresets"
import { useScreenPresetActions } from "../composables/useScreenPresetActions"
import ScreenConditionDialog from "../components/screening/ScreenConditionDialog.vue"

// --- Catalog list (existing) ---------------------------------------------
const instruments = ref<Instrument[]>([])
const loading = ref(false)
const error = ref("")
// Codes in the user's 黑名单 futures group, excluded from the catalog.
const blacklistCodes = ref<Set<string>>(new Set())
// The catalog only shows non-blacklisted 期货指数 (XX8888) contracts.
const catalogList = computed(() =>
  instruments.value.filter(
    (i) => classifyFutures(i.code) === "index" && !blacklistCodes.value.has(i.code),
  ),
)

// Which panel is shown: the instrument catalog, the screening results, or the
// analysis quadrants / momentum ranking.
const view = ref<"catalog" | "screen" | "analyze">("catalog")

// Kline modal state
const klineSymbol = ref("")
const klineName = ref("")
const klineMarket = ref("")
const showKlineModal = ref(false)

// Batch image-wall modal over the current screening results.
const showGridModal = ref(false)

// --- Screening scope -----------------------------------------------------
// Futures-scoped screening: only futures groups are offered.
const groups = ref<Group[]>([])
// "all" screens every futures contract (incl. ungrouped); otherwise a group id.
const groupSelection = ref<string>("all")
// A "持仓" (holdings) group, if present, is surfaced first in the dropdown.
const holdingGroup = computed(() => groups.value.find((g) => g.name === "持仓"))
const otherGroups = computed(() => groups.value.filter((g) => g.name !== "持仓"))
// Futures category narrows the screen to one domain; "" means every category.
const futuresCategory = ref<"" | "index" | "continuous" | "main">("index")

// Backend scope for a run: all futures by type, or a single group's instruments.
// ``futures_category`` is forwarded so the backend narrows + routes per domain.
const screenScope = computed<{
  group_ids: number[]
  instrument_type?: string
  futures_category?: "index" | "continuous" | "main"
}>(() => {
  const cat = futuresCategory.value || undefined
  if (groupSelection.value === "all") {
    return { group_ids: [], instrument_type: "futures", futures_category: cat }
  }
  const id = Number(groupSelection.value)
  return { group_ids: Number.isNaN(id) ? [] : [id], futures_category: cat }
})
const hasScope = computed(
  () => screenScope.value.instrument_type !== undefined || screenScope.value.group_ids.length > 0,
)

const screeners = ref<ScreenerDescriptor[]>([])
const frequencies = ref<FrequencyOption[]>([])
const configError = ref("")

// --- Shared condition builder (see composables/useConditionBuilder) -------
const {
  conditions,
  nextId,
  screenerParams,
  isMultiFreq,
  multiFreqLabel,
  addCondition,
  removeCondition,
  changeScreener,
  addPeriod,
  removePeriod,
} = useConditionBuilder(screeners, frequencies)

// Quick-select presets for this page (server-backed).
const presetsApi = useScreenPresets("futures", screeners, frequencies, nextId)
const { presets, loadError: presetLoadError, load: loadPresets } = presetsApi
const {
  presetWarnings,
  presetFullyInvalid,
  onApplyPreset,
  onSavePreset,
  onRemovePreset,
  dismissPresetBanner,
} = useScreenPresetActions(presetsApi, conditions, computed(() => canRun.value))

const showDialog = ref(false)
const screening = ref(false)
const screenError = ref("")

// --- Results table (intersection of indicator × period conditions) -------
interface ScoreRow {
  code: string
  name: string
  scores: Record<string, number>
  // Per-leaf hit snapshots (e.g. dual_slope_gate's 滤-window score rides here).
  snapshots: Record<string, Record<string, unknown>>
  // Latest quote, folded in when the live-quote toggle is on.
  changePct?: number | null
  price?: number | null
}
interface LeafColumn {
  key: string
  screener: string
  freq: string
  label: string
  params: Record<string, unknown>
}
interface ColumnGroup {
  screener: string
  label: string
  leaves: LeafColumn[]
}
const columnGroups = ref<ColumnGroup[]>([])
const leafColumns = computed<LeafColumn[]>(() => columnGroups.value.flatMap((g) => g.leaves))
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
const wallItems = computed(() =>
  sortedRows.value.map((r) => ({ code: r.code, name: r.name, market: futuresMarket(r.code) })),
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
    klineMarket.value = futuresMarket(code)
    showKlineModal.value = true
    return
  }
  batch.value = { list, index }
}

// Catalog (pre-screening) name click: open a batch over the visible catalog so
// A/D steps through the same 期货指数 list the user is looking at, mirroring the
// screening-results behaviour.
function openCatalogKline(code: string): void {
  const list = catalogList.value.map((i) => ({ code: i.code, name: i.name, scores: {}, snapshots: {} }))
  const index = list.findIndex((r) => r.code === code)
  if (index < 0) return
  batch.value = { list, index }
}
const loadingKeys = ref<string[]>([])
const sortKey = ref<string>("")
const sortDir = ref<"desc" | "asc">("desc")
useQuoteSortGuard(sortKey, sortDir, leafColumns)
useLiveQuoteRefetch(rows, () => futuresMarket, loading)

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
    const leaf = leafColumns.value.find((item) => item.key === key)
    return leaf
      ? compareScreenScores(leaf.screener, leaf.params, av, bv, sortDir.value)
      : (bv - av) * sign
  })
})

function toggleSort(key: string) {
  if (sortKey.value === key) {
    sortDir.value = sortDir.value === "desc" ? "asc" : "desc"
  } else {
    sortKey.value = key
    const leaf = leafColumns.value.find((item) => item.key === key)
    sortDir.value = leaf
      ? defaultScreenSortDirection(leaf.screener, leaf.params)
      : "desc"
  }
}

// Batch add-to-group over the screening results (desktop/tablet only; the
// checkbox column and action bar are hidden on phones).
const tier = useViewportTier()
const showBatch = computed(() => tier.value !== "phone")
const { isSelected, toggle, allSelected, toggleAll, clear: clearSelection, selectedItems } =
  useRowSelection(sortedRows)

// Shared live-quote toggle (default on, persisted). When on, screened results get
// 涨跌幅/价格 columns fetched per-code (futures route to their cn_future_* domain);
// when off, no columns and no quote requests.
const { enabled: liveQuotes, showChange, showPrice } = useLiveQuoteToggle()
const { loadQuotes } = useLiveQuotes()

const canRun = computed(
  () =>
    hasScope.value &&
    (conditions.value.length === 0 || conditions.value.every((c) => c.periods.length > 0)) &&
    !screening.value,
)

// --- Analysis (趋势象限 / 动量排名) over the current futures scope -----------
// Within "analyze" mode, which analysis tab is active.
const analysisTab = ref<"quadrant" | "momentum">("quadrant")
// Analysis strategy picker dropdown visibility.
const showAnalysisPicker = ref(false)

// Trend analysis (short/long quadrant scoring).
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

async function analyze() {
  if (!hasScope.value || analyzing.value) return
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
      const res = await runScreen({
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

async function load() {
  loading.value = true
  error.value = ""
  try {
    instruments.value = await listInstruments("futures")
  } catch {
    error.value = "加载期货列表失败"
  } finally {
    loading.value = false
  }
}

onMounted(async () => {
  await load()
  try {
    const [groupList, catalog] = await Promise.all([listGroups("futures"), getScreeners()])
    groups.value = groupList
    // Default the dropdown to the "持仓" group when it exists.
    if (holdingGroup.value) groupSelection.value = String(holdingGroup.value.id)
    screeners.value = catalog.screeners
    frequencies.value = catalog.frequencies
    await loadPresets()
    // Load the 黑名单 group members so the catalog can exclude them.
    const blacklist = groupList.find((g) => g.name === "黑名单")
    if (blacklist) {
      const members = await listGroupInstruments(blacklist.id)
      blacklistCodes.value = new Set(members.map((m) => m.code))
    }
  } catch {
    configError.value = "加载筛选配置失败"
  }
})

function openDialog() {
  screenError.value = ""
  showDialog.value = true
}

async function run() {
  if (!canRun.value) return
  screening.value = true
  screenError.value = ""
  view.value = "screen"

  // No conditions: just list instruments in scope without screening.
  if (conditions.value.length === 0) {
    try {
      let instruments: { code: string; name: string }[]
      const groupId = Number(groupSelection.value)
      if (groupSelection.value !== "all" && !Number.isNaN(groupId)) {
        instruments = await listGroupInstruments(groupId)
      } else {
        instruments = await listInstruments("futures")
      }
      // Narrow to the selected 合约类型 (default 指数), matching the screening
      // scope's futures_category so the listing isn't every contract type.
      const cat = futuresCategory.value
      if (cat) instruments = instruments.filter((i) => classifyFutures(i.code) === cat)
      rows.value = instruments.map((i) => ({ code: i.code, name: i.name, scores: {}, snapshots: {} }))
      columnGroups.value = []
      hasRun.value = true
      showDialog.value = false
      // Enrich with the latest 涨跌幅/价格 snapshot when the toggle is on.
      if (liveQuotes.value) await loadQuotes(rows, futuresMarket)
    } catch {
      screenError.value = "加载标的列表失败"
    } finally {
      screening.value = false
    }
    return
  }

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
      const params = effectiveScreenParams(p.params, screenerParams(c.screener))
      const freqLabel = frequencies.value.find((f) => f.value === p.freq)?.label ?? p.freq
      // Append enum param values to the leaf label so columns like "MA20 日线" / "MA60 日线" are distinguishable.
      const enumParts = screenerParams(c.screener)
        .filter((sp) => sp.type === "enum" && params[sp.name] != null)
        .map((sp) => {
          const opt = sp.options?.find((o) => o.value === params[sp.name])
          return opt?.label ?? String(params[sp.name])
        })
      return {
        key: `${c.id}:${p.id}`,
        screener: c.screener,
        freq: p.freq,
        label: screenColumnLabel(c.screener, params, enumParts, freqLabel),
        params,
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
      params: { ...l.params },
    })),
  }))
  rows.value = []
  loadingKeys.value = leaves.map((l) => l.key)
  hasRun.value = true
  showDialog.value = false
  sortKey.value = leaves[0]?.key ?? ""
  sortDir.value = leaves[0]
    ? defaultScreenSortDirection(leaves[0].screener, leaves[0].params)
    : "desc"

  // Per-leaf outcomes; the visible rows are the AND of every completed leaf,
  // with skipped codes excused (see andFilterLeafHits).
  const outcomes = new Map<
    string,
    LeafOutcome<{ name: string; score: number; snapshot: Record<string, unknown> }>
  >()

  function rebuild() {
    rows.value = andFilterLeafHits(
      leaves.map((l) => l.key),
      outcomes,
    ).map(({ code, hits }) => {
      const scores: Record<string, number> = {}
      const snapshots: Record<string, Record<string, unknown>> = {}
      let name = code
      for (const [key, hit] of Object.entries(hits)) {
        scores[key] = hit.score
        snapshots[key] = hit.snapshot
        name = hit.name
      }
      return { code, name, scores, snapshots }
    })
  }

  // Group leaves by frequency: one runScreenBatch per frequency group so the
  // first-finishing frequency renders progressively, while same-frequency
  // columns still share a single request.
  const freqGroups = new Map<string, typeof leaves>()
  for (const l of leaves) {
    const group = freqGroups.get(l.freq)
    if (group) group.push(l)
    else freqGroups.set(l.freq, [l])
  }
  await Promise.all(
    [...freqGroups.values()].map((groupLeaves) =>
      runScreenBatch({
        ...screenScope.value,
        jobs: groupLeaves.map((l) => ({
          key: l.key,
          screener: l.screener,
          frequency: l.freq,
          params: l.params,
        })),
      })
        .then(({ items }) => {
          for (const item of items) {
            const leaf = groupLeaves.find((l) => l.key === item.key)
            if (!leaf) continue
            if (item.run) {
              const m = new Map<
                string,
                { name: string; score: number; snapshot: Record<string, unknown> }
              >()
              for (const r of item.run.results)
                m.set(r.code, { name: r.name, score: r.score, snapshot: r.snapshot })
              outcomes.set(leaf.key, { hits: m, skipped: new Set(item.run.skipped) })
            } else if (item.error) {
              screenError.value = screenError.value || item.error || "部分条件筛选失败"
            }
          }
          rebuild()
        })
        .catch((e: unknown) => {
          const detail =
            (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
          screenError.value = screenError.value || detail || "部分条件筛选失败"
        })
        .finally(() => {
          const done = new Set(groupLeaves.map((l) => l.key))
          loadingKeys.value = loadingKeys.value.filter((v) => !done.has(v))
        }),
    ),
  )
  // When the toggle is on, enrich the screened results with the latest price.
  if (liveQuotes.value) await loadQuotes(rows, futuresMarket)
  screening.value = false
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

function displayScore(leaf: LeafColumn, score: number): number {
  return displayScreenScore(leaf.screener, leaf.params, score)
}

// dual_slope_gate cells append the secondary (filter) window's score from the
// hit snapshot, so one column carries both window values ("主值 / 滤值").
function secondaryText(leaf: LeafColumn, row: ScoreRow): string {
  const v = screenSecondaryValue(leaf.screener, leaf.params, row.snapshots[leaf.key])
  return v === undefined ? "" : ` / ${formatScore(v)}`
}

// %B is a position-in-band ratio, not a signed score, so it gets its own banded
// palette (see utils/percentB); every other screener keeps the red/green split.
function cellColor(leaf: LeafColumn, v: number): string {
  return leaf.screener === "boll_percent_b"
    ? percentBColorClass(v)
    : scoreColor(displayScore(leaf, v))
}
</script>

<template>
  <div>
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-wrap items-center gap-3">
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
            :disabled="!hasScope || analyzing"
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
          v-if="hasRun || view === 'analyze'"
          type="button"
          @click="view = view === 'catalog' ? 'screen' : 'catalog'"
          class="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md border border-gray-300 bg-white px-3 py-1.5 text-sm font-medium text-gray-700 transition hover:bg-gray-50"
        >
          {{ view === "catalog" ? "查看筛选结果" : "返回目录" }}
        </button>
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
        <BatchGroupAssignBar
          v-if="view === 'screen' && hasRun && rows.length && showBatch"
          :type="'futures'"
          :selected="selectedItems"
          @assigned="clearSelection"
        />
      </div>
      <span v-if="view === 'screen' && hasRun" class="text-sm text-gray-500">
        命中 <strong class="text-gray-900">{{ rows.length }}</strong> 只
        · {{ columnGroups.length }} 指标 · {{ leafColumns.length }} 条件
        <template v-if="loadingKeys.length"> · 加载中…</template>
      </span>
      <span v-else-if="view === 'analyze' && analysisRan" class="text-sm text-gray-500">
        <template v-if="analysisTab === 'quadrant'">
          分析 <strong class="text-gray-900">{{ analysisRows.length }}</strong> 只
          <template v-if="analysisSkipped.length"> · {{ analysisSkipped.length }} 只数据不足</template>
        </template>
        <template v-else>
          分析 <strong class="text-gray-900">{{ momentumRows.length }}</strong> 只
          <template v-if="momentumSkipped.length"> · {{ momentumSkipped.length }} 只数据不足</template>
        </template>
        <template v-if="analyzing"> · 分析中…</template>
      </span>
    </div>

    <p v-if="configError" class="mt-4 rounded-md bg-amber-50 px-3 py-2 text-sm text-amber-700">
      {{ configError }}
    </p>
    <p v-if="view === 'catalog' && error" class="mt-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ error }}
    </p>
    <p v-else-if="view === 'screen' && screenError && hasRun" class="mt-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ screenError }}
    </p>

    <!-- Catalog list -->
    <section v-if="view === 'catalog'" class="mt-4 overflow-x-auto rounded-xl border border-gray-200 bg-white shadow-sm">
      <table v-if="catalogList.length" class="w-full text-left text-sm">
        <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500">
          <tr>
            <th class="px-4 py-3 font-medium">代码</th>
            <th class="px-4 py-3 font-medium">名称</th>
            <th class="px-4 py-3 font-medium">分类</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="inst in catalogList" :key="inst.id" class="border-b border-gray-100">
            <td class="px-4 py-2 font-mono text-gray-900">{{ inst.code }}</td>
            <td class="px-4 py-2 text-gray-700">
              <button type="button" class="text-blue-600 hover:text-blue-800 hover:underline" @click="openCatalogKline(inst.code)">{{ inst.name }}</button>
            </td>
            <td class="px-4 py-2">
              <span
                class="inline-block rounded-full px-2 py-0.5 text-xs font-medium"
                :class="classifyColor(classifyLabel(inst.code))"
              >
                {{ classifyLabel(inst.code) }}
              </span>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="loading" class="px-4 py-10 text-center text-sm text-gray-400">
        加载中...
      </p>
      <p v-else class="px-4 py-10 text-center text-sm text-gray-400">
        暂无期货数据，请前往 系统管理 → 标的管理 → 期货 获取。
      </p>
    </section>

    <!-- Screening results -->
    <section v-else-if="view === 'screen'" class="mt-4 overflow-x-auto rounded-xl border border-gray-200 bg-white shadow-sm">
      <table v-if="hasRun" class="w-full text-left text-sm" :class="[tableClass, cellPadClass]">
        <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500">
          <tr>
            <th v-if="showBatch" rowspan="2" class="w-10 px-3 py-3 text-center align-bottom">
              <input type="checkbox" class="cursor-pointer" :checked="allSelected" title="全选 / 取消全选" @change="toggleAll" />
            </th>
            <th rowspan="2" class="px-4 py-3 align-bottom font-medium" :class="firstColHeadClass">代码</th>
            <th rowspan="2" class="px-4 py-3 align-bottom font-medium">名称</th>
            <th v-if="showChange" rowspan="2" class="px-4 py-3 text-right align-bottom font-medium">
              <button type="button" @click="toggleSort('__chg')" class="inline-flex items-center gap-1 uppercase hover:text-gray-700">
                涨跌幅
                <span v-if="sortKey === '__chg'" class="text-gray-400">{{ sortDir === "desc" ? "↓" : "↑" }}</span>
              </button>
            </th>
            <th v-if="showPrice" rowspan="2" class="px-4 py-3 text-right align-bottom font-medium">
              <button type="button" @click="toggleSort('__price')" class="inline-flex items-center gap-1 uppercase hover:text-gray-700">
                价格
                <span v-if="sortKey === '__price'" class="text-gray-400">{{ sortDir === "desc" ? "↓" : "↑" }}</span>
              </button>
            </th>
            <th
              v-for="g in columnGroups"
              :key="g.screener"
              :colspan="g.leaves.length"
              class="border-l border-gray-200 px-4 py-2 text-center font-semibold normal-case text-gray-600"
            >
              {{ g.label }}
            </th>
          </tr>
          <tr>
            <template v-for="l in leafColumns" :key="l.key">
              <th
                class="px-4 py-2 font-medium"
                :class="groupStartKeys.has(l.key) ? 'border-l border-gray-200' : ''"
              >
                <button
                  type="button"
                  @click="toggleSort(l.key)"
                  class="inline-flex items-center gap-1 uppercase hover:text-gray-700"
                >
                  {{ l.label }}
                  <span v-if="sortKey === l.key" class="text-gray-400">
                    {{ sortDir === "desc" ? "\u2193" : "\u2191" }}
                  </span>
                  <span v-if="loadingKeys.includes(l.key)" class="ml-1 text-gray-300">…</span>
                </button>
              </th>
            </template>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in sortedRows" :key="row.code" class="border-b border-gray-100">
            <td v-if="showBatch" class="w-10 px-3 py-2 text-center">
              <input type="checkbox" class="cursor-pointer" :checked="isSelected(row.code)" @change="toggle(row.code)" />
            </td>
            <td class="px-4 py-2 font-mono text-gray-900" :class="firstColCellClass">{{ row.code }}</td>
            <td class="px-4 py-2">
              <button type="button" class="text-blue-600 hover:text-blue-800 hover:underline" @click="openKline(row.code, row.name)">{{ row.name }}</button>
            </td>
            <td v-if="showChange" class="px-4 py-2 text-right font-medium">
              <span v-if="row.changePct != null" :class="scoreColor(row.changePct)">{{ formatPct(row.changePct) }}</span>
              <span v-else class="text-gray-300">—</span>
            </td>
            <td v-if="showPrice" class="px-4 py-2 text-right tabular-nums text-gray-900">
              <span v-if="row.price != null">{{ formatPrice(row.price) }}</span>
              <span v-else class="text-gray-300">—</span>
            </td>
            <td
              v-for="l in leafColumns"
              :key="l.key"
              class="px-4 py-2 text-gray-900"
              :class="groupStartKeys.has(l.key) ? 'border-l border-gray-200' : ''"
            >
              <span v-if="row.scores[l.key] !== undefined" :class="cellColor(l, row.scores[l.key])" class="font-medium">
                {{ formatScore(displayScore(l, row.scores[l.key])) }}
                <span v-if="secondaryText(l, row)" class="text-xs font-normal text-gray-400">{{ secondaryText(l, row) }}</span>
              </span>
              <span v-else-if="loadingKeys.includes(l.key)" class="text-gray-300">…</span>
              <span v-else class="text-gray-300">—</span>
            </td>
          </tr>
          <tr v-if="!rows.length">
            <td
              :colspan="leafColumns.length + 2 + (showChange ? 1 : 0) + (showPrice ? 1 : 0)"
              class="px-4 py-10 text-center text-sm text-gray-400"
            >
              {{ loadingKeys.length ? "加载中…" : "没有同时满足所有条件的期货。" }}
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
          <h2 class="text-base font-semibold text-gray-900">期货筛选</h2>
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
          <ScreenConditionDialog
            :conditions="conditions"
            :screeners="screeners"
            :frequencies="frequencies"
            :presets="presets"
            :preset-load-error="presetLoadError"
            :can-run="canRun"
            :preset-warnings="presetWarnings"
            :preset-fully-invalid="presetFullyInvalid"
            :show-live-quotes="true"
            :screener-params="screenerParams"
            :is-multi-freq="isMultiFreq"
            :multi-freq-label="multiFreqLabel"
            :add-condition="addCondition"
            :remove-condition="removeCondition"
            :change-screener="changeScreener"
            :add-period="addPeriod"
            :remove-period="removePeriod"
            @apply="onApplyPreset"
            @save="onSavePreset"
            @remove="onRemovePreset"
            @dismiss="dismissPresetBanner"
          >
            <!-- Futures groups + category -->
            <div class="grid gap-4 sm:grid-cols-2">
              <div>
                <h3 class="text-sm font-semibold text-gray-700">期货分组</h3>
                <p v-if="groups.length === 0" class="mt-2 text-sm text-gray-400">
                  暂无期货分组，可在「全部分组」范围内筛选。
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
              <div>
                <h3 class="text-sm font-semibold text-gray-700">合约类型</h3>
                <select
                  v-model="futuresCategory"
                  class="mt-2 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
                >
                  <option value="">全部类型</option>
                  <option value="index">期货指数</option>
                  <option value="continuous">主力连续</option>
                  <option value="main">主力合约</option>
                </select>
              </div>
            </div>
          </ScreenConditionDialog>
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
            {{ screening ? "筛选中..." : "运行筛选" }}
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
    :market="futuresMarket(batchCurrent.code)"
    :type="'futures'"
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
    :market="klineMarket"
    :type="'futures'"
    @close="showKlineModal = false"
  />

  <!-- Batch image wall -->
  <KlineGridModal
    v-if="showGridModal"
    title="期货筛选结果"
    :items="wallItems"
    :type="'futures'"
    @close="showGridModal = false"
  />
</template>
