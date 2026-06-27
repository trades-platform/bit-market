<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue"
import { listGroups, listGroupInstruments, type Group } from "../api/groups"
import {
  getScreeners,
  runScreenBatch,
  type ScreenerDescriptor,
  type FrequencyOption,
} from "../api/screening"
import KlineModal from "../components/chart/KlineModal.vue"
import KlineGridModal from "../components/chart/KlineGridModal.vue"
import { useResponsiveTable } from "../composables/useResponsiveTable"
import { useConditionBuilder } from "../composables/useConditionBuilder"
import { listInstruments } from "../api/instruments"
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
    const groupList = await listGroups(market.value)
    groups.value = groupList
    const holding = groupList.find((g) => g.name === "持仓")
    groupSelection.value = holding ? String(holding.id) : "all"
  } catch {
    // Groups may not exist for this market yet — not fatal.
    groups.value = []
    groupSelection.value = "all"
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

// When the market changes, reload groups and reset results.
watch(market, async () => {
  rows.value = []
  columnGroups.value = []
  hasRun.value = false
  error.value = ""
  await loadGroups()
})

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
        <button
          v-if="hasRun && rows.length"
          type="button"
          @click="showGridModal = true"
          class="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md border border-gray-300 bg-white px-3 py-1.5 text-sm font-medium text-gray-700 transition hover:bg-gray-50"
        >
          <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M4 5h6v6H4zM14 5h6v6h-6zM4 15h6v4H4zM14 15h6v4h-6z" />
          </svg>
          图片墙
        </button>
      </div>
      <span v-if="hasRun" class="text-sm text-gray-500">
        命中 <strong class="text-gray-900">{{ rows.length }}</strong> 只
        <template v-if="!quoteMode"> · {{ leafColumns.length }} 个周期</template>
        <template v-if="loadingKeys.length"> · 加载中…</template>
      </span>
    </div>

    <p v-if="configError" class="mt-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ configError }}
    </p>
    <p v-else-if="error && hasRun" class="mt-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ error }}
    </p>

    <section class="mt-4 overflow-x-auto rounded-xl border border-gray-200 bg-white shadow-sm">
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
