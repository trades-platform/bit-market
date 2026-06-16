<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import { listInstruments, type Instrument } from "../api/instruments"
import { listGroups, listGroupInstruments, type Group } from "../api/groups"
import {
  getScreeners,
  runScreen,
  type ScreenerDescriptor,
  type ScreenerParamSpec,
  type FrequencyOption,
} from "../api/screening"
import { classifyFutures, classifyLabel, classifyColor, futuresMarket } from "../utils/futures"
import KlineModal from "../components/chart/KlineModal.vue"
import KlineGridModal from "../components/chart/KlineGridModal.vue"
import { useResponsiveTable } from "../composables/useResponsiveTable"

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

// Which panel is shown: the instrument catalog or the screening results.
const view = ref<"catalog" | "screen">("catalog")

// Kline modal state
const klineSymbol = ref("")
const klineName = ref("")
const klineMarket = ref("")
const showKlineModal = ref(false)
function openKline(code: string, name: string) {
  klineSymbol.value = code
  klineName.value = name
  klineMarket.value = futuresMarket(code)
  showKlineModal.value = true
}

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

// --- Condition builder (mirrors the ETF / A-share flow) ------------------
interface PeriodCond {
  id: number
  freq: string
  params: Record<string, unknown>
}
interface Condition {
  id: number
  screener: string
  periods: PeriodCond[]
}
const conditions = ref<Condition[]>([])
let condUid = 0

function screenerParams(name: string): ScreenerParamSpec[] {
  return screeners.value.find((s) => s.name === name)?.params ?? []
}
function defaultParams(name: string): Record<string, unknown> {
  const row: Record<string, unknown> = {}
  for (const p of screenerParams(name)) row[p.name] = p.default
  return row
}
function defaultFreq(): string {
  const has = frequencies.value.some((f) => f.value === "1d")
  return has ? "1d" : frequencies.value[0]?.value ?? "1d"
}
function makePeriod(screener: string): PeriodCond {
  return { id: ++condUid, freq: defaultFreq(), params: defaultParams(screener) }
}
function makeCondition(screener: string): Condition {
  return { id: ++condUid, screener, periods: [makePeriod(screener)] }
}
function addCondition() {
  const first = screeners.value[0]?.name
  if (!first) return
  conditions.value.push(makeCondition(first))
}
function removeCondition(id: number) {
  if (conditions.value.length <= 1) return
  conditions.value = conditions.value.filter((c) => c.id !== id)
}
function changeScreener(cond: Condition, name: string) {
  cond.screener = name
  for (const p of cond.periods) p.params = defaultParams(name)
}
function addPeriod(cond: Condition) {
  cond.periods.push(makePeriod(cond.screener))
}
function removePeriod(cond: Condition, id: number) {
  if (cond.periods.length <= 1) return
  cond.periods = cond.periods.filter((p) => p.id !== id)
}

const showDialog = ref(false)
const screening = ref(false)
const screenError = ref("")

// --- Results table (intersection of indicator × period conditions) -------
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

const canRun = computed(
  () =>
    hasScope.value &&
    conditions.value.length > 0 &&
    conditions.value.every((c) => c.periods.length > 0) &&
    !screening.value,
)

function cleanParams(raw: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(raw)) {
    if (v === "" || v === null || v === undefined) continue
    out[k] = v
  }
  return out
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
    if (catalog.screeners.length) {
      conditions.value = [makeCondition(catalog.screeners[0].name)]
    }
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
      const freqLabel = frequencies.value.find((f) => f.value === p.freq)?.label ?? p.freq
      // Append enum param values to the leaf label so columns like "MA20 日线" / "MA60 日线" are distinguishable.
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

  const hits = new Map<string, Map<string, { name: string; score: number }>>()

  function rebuild() {
    const completed = leaves.filter((l) => hits.has(l.key))
    if (!completed.length) {
      rows.value = []
      return
    }
    let codes: string[] | null = null
    for (const l of completed) {
      const m = hits.get(l.key)!
      codes = codes === null ? [...m.keys()] : codes.filter((c) => m.has(c))
    }
    const out: ScoreRow[] = []
    for (const code of codes ?? []) {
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
        ...screenScope.value,
        screener: l.screener,
        frequency: l.freq,
        params: l.params,
      })
        .then((res) => {
          const m = new Map<string, { name: string; score: number }>()
          for (const r of res.results) m.set(r.code, { name: r.name, score: r.score })
          hits.set(l.key, m)
          rebuild()
        })
        .catch((e: unknown) => {
          const detail =
            (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
          screenError.value = screenError.value || detail || "部分条件筛选失败"
        })
        .finally(() => {
          loadingKeys.value = loadingKeys.value.filter((v) => v !== l.key)
        }),
    ),
  )
  screening.value = false
}

function formatScore(v: number): string {
  return Number.isInteger(v) ? String(v) : v.toFixed(2)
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
        <button
          v-if="hasRun"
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
          批量看图
        </button>
      </div>
      <span v-if="view === 'screen' && hasRun" class="text-sm text-gray-500">
        命中 <strong class="text-gray-900">{{ rows.length }}</strong> 只
        · {{ columnGroups.length }} 指标 · {{ leafColumns.length }} 条件
        <template v-if="loadingKeys.length"> · 加载中…</template>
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
            <td class="px-4 py-2 text-gray-700">{{ inst.name }}</td>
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
    <section v-else class="mt-4 overflow-x-auto rounded-xl border border-gray-200 bg-white shadow-sm">
      <table v-if="hasRun" class="w-full text-left text-sm" :class="[tableClass, cellPadClass]">
        <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500">
          <tr>
            <th rowspan="2" class="px-4 py-3 align-bottom font-medium" :class="firstColHeadClass">代码</th>
            <th rowspan="2" class="px-4 py-3 align-bottom font-medium">名称</th>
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
            <td class="px-4 py-2 font-mono text-gray-900" :class="firstColCellClass">{{ row.code }}</td>
            <td class="px-4 py-2">
              <button type="button" class="text-blue-600 hover:text-blue-800 hover:underline" @click="openKline(row.code, row.name)">{{ row.name }}</button>
            </td>
            <td
              v-for="l in leafColumns"
              :key="l.key"
              class="px-4 py-2 text-gray-900"
              :class="groupStartKeys.has(l.key) ? 'border-l border-gray-200' : ''"
            >
              <span v-if="row.scores[l.key] !== undefined" :class="scoreColor(row.scores[l.key])" class="font-medium">
                {{ formatScore(row.scores[l.key]) }}
              </span>
              <span v-else-if="loadingKeys.includes(l.key)" class="text-gray-300">…</span>
              <span v-else class="text-gray-300">—</span>
            </td>
          </tr>
          <tr v-if="!rows.length">
            <td
              :colspan="leafColumns.length + 2"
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

          <!-- Conditions -->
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
              <div v-for="(c, ci) in conditions" :key="c.id">
                <div class="flex items-center gap-2 px-1 py-1.5">
                  <span class="text-xs tabular-nums text-gray-300">{{ ci + 1 }}</span>
                  <select
                    :value="c.screener"
                    @change="changeScreener(c, ($event.target as HTMLSelectElement).value)"
                    class="flex-1 rounded-md border border-gray-300 px-2 py-1.5 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
                  >
                    <option v-for="s in screeners" :key="s.name" :value="s.name">
                      {{ s.label }}
                    </option>
                  </select>
                  <button
                    type="button"
                    @click="removeCondition(c.id)"
                    :disabled="conditions.length === 1"
                    class="rounded-md p-1 text-gray-400 transition hover:bg-gray-200 hover:text-gray-600 disabled:cursor-not-allowed disabled:opacity-40"
                    title="删除指标"
                  >
                    <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
                    </svg>
                  </button>
                </div>

                <div class="space-y-1.5 pl-5">
                  <div
                    v-for="p in c.periods"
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

                    <template v-for="param in screenerParams(c.screener)" :key="param.name">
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
                      @click="removePeriod(c, p.id)"
                      :disabled="c.periods.length === 1"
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
                    @click="addPeriod(c)"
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
            {{ screening ? "筛选中..." : "运行筛选" }}
          </button>
        </footer>
      </div>
    </div>
  </div>

  <!-- Kline Modal -->
  <KlineModal
    v-if="showKlineModal"
    :symbol="klineSymbol"
    :name="klineName"
    :market="klineMarket"
    @close="showKlineModal = false"
  />

  <!-- Batch image wall -->
  <KlineGridModal
    v-if="showGridModal"
    title="期货筛选结果"
    :items="sortedRows.map((r) => ({ code: r.code, name: r.name, market: futuresMarket(r.code) }))"
    @close="showGridModal = false"
  />
</template>
