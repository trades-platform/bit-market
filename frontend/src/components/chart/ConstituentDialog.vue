<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, ref } from "vue"
import { getMembers, type MemberItem } from "../../api/members"
import {
  getScreeners,
  runScreen,
  type ScreenerDescriptor,
  type ScreenerParamSpec,
  type FrequencyOption,
} from "../../api/screening"
import KlineModal from "./KlineModal.vue"
import KlineGridModal from "./KlineGridModal.vue"
import { useResponsiveTable } from "../../composables/useResponsiveTable"

// A full-screen, stackable (the user calls it "non-modal") dialog over an ETF's
// holdings. The indicator filter mirrors EtfView's screening flow — multiple
// indicators, each with its own periods, AND-combined — but scoped to the ETF's
// constituent codes instead of groups/type. Child chart dialogs render at z-50
// on top of this z-40 dialog; opening one does NOT close us (cover-return).
const props = defineProps<{ code: string; name?: string }>()
const emit = defineEmits<{ close: [] }>()

// --- Holdings ---
const members = ref<MemberItem[]>([])
const memberName = computed(() => {
  const m = new Map<string, string>()
  for (const x of members.value) m.set(x.code, x.name)
  return m
})
const loading = ref(false)
const error = ref("")

// --- Screener catalog ---
const screeners = ref<ScreenerDescriptor[]>([])
const frequencies = ref<FrequencyOption[]>([])

// --- Condition builder: each condition is one indicator with its own periods;
// every period carries its own frequency + params. The result is the AND
// intersection across every indicator x period leaf. (Mirrors EtfView.) ---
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
  return frequencies.value.some((f) => f.value === "1d")
    ? "1d"
    : (frequencies.value[0]?.value ?? "1d")
}
// A multi-frequency screener (e.g. 趋势象限) fetches its own fixed frequencies and
// ignores the per-period freq, so the UI locks the selector for it.
function isMultiFreq(name: string): boolean {
  return (screeners.value.find((s) => s.name === name)?.frequencies.length ?? 0) > 0
}
function multiFreqLabel(name: string): string {
  const d = screeners.value.find((s) => s.name === name)
  if (!d?.frequencies.length) return ""
  return d.frequencies.map((v) => frequencies.value.find((f) => f.value === v)?.label ?? v).join("+")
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

function cleanParams(raw: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(raw)) {
    if (v === "" || v === null || v === undefined) continue
    out[k] = v
  }
  return out
}

// --- Run state ---
const showFilter = ref(false)
const running = ref(false)
const runError = ref("")
const hasRun = ref(false)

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
const rows = ref<ScoreRow[]>([])
const loadingKeys = ref<string[]>([])
const sortKey = ref("")
const sortDir = ref<"desc" | "asc">("desc")
const { tableClass, firstColHeadClass, firstColCellClass, cellPadClass } = useResponsiveTable(
  computed(() => leafColumns.value.length),
)
const groupStartKeys = computed(
  () => new Set(columnGroups.value.map((g) => g.leaves[0]?.key).filter(Boolean)),
)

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

async function run() {
  if (running.value) return
  if (!conditions.value.length || conditions.value.some((c) => !c.periods.length)) return
  running.value = true
  runError.value = ""
  hasRun.value = true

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
        : (frequencies.value.find((f) => f.value === p.freq)?.label ?? p.freq)
      const enumParts = screenerParams(c.screener)
        .filter((sp) => sp.type === "enum" && p.params[sp.name] != null)
        .map((sp) => sp.options?.find((o) => o.value === p.params[sp.name])?.label ?? String(p.params[sp.name]))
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
  sortKey.value = leaves[0]?.key ?? ""
  sortDir.value = "desc"
  showFilter.value = false

  const codes = members.value.map((m) => m.code)
  // Per-leaf hit maps (key -> code -> score); visible rows are the intersection
  // of codes that hit in EVERY completed leaf (AND filter).
  const hits = new Map<string, Map<string, number>>()

  function rebuild() {
    const completed = leaves.filter((l) => hits.has(l.key))
    if (!completed.length) {
      rows.value = []
      return
    }
    let inter: string[] | null = null
    for (const l of completed) {
      const m = hits.get(l.key)!
      inter = inter === null ? [...m.keys()] : inter.filter((c) => m.has(c))
    }
    const out: ScoreRow[] = []
    for (const code of inter ?? []) {
      const scores: Record<string, number> = {}
      for (const l of completed) scores[l.key] = hits.get(l.key)!.get(code)!
      out.push({ code, name: memberName.value.get(code) ?? code, scores })
    }
    rows.value = out
  }

  await Promise.all(
    leaves.map((l) =>
      runScreen({
        codes,
        group_ids: [],
        screener: l.screener,
        frequency: l.freq,
        params: l.params,
      })
        .then((res) => {
          const m = new Map<string, number>()
          for (const r of res.results) m.set(r.code, r.score)
          hits.set(l.key, m)
          rebuild()
        })
        .catch((e: unknown) => {
          const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
          runError.value = runError.value || detail || "部分条件筛选失败"
        })
        .finally(() => {
          loadingKeys.value = loadingKeys.value.filter((v) => v !== l.key)
        }),
    ),
  )
  running.value = false
}

function clearFilter() {
  hasRun.value = false
  rows.value = []
  columnGroups.value = []
  runError.value = ""
}

// What the batch wall charts: the intersection (filtered) or all holdings.
const batchItems = computed(() =>
  hasRun.value
    ? sortedRows.value.map((r) => ({ code: r.code, name: r.name }))
    : members.value.map((m) => ({ code: m.code, name: m.name })),
)

// --- Child charts (cover-return) ---
const kline = ref<{ code: string; name: string } | null>(null)
const showGrid = ref(false)
function openKline(code: string, name: string) {
  kline.value = { code, name }
}

// ESC: filter panel open → close it; child chart open → it handles its own ESC;
// otherwise close the dialog.
function onEsc(e: KeyboardEvent) {
  if (e.key !== "Escape") return
  if (showFilter.value) {
    showFilter.value = false
    return
  }
  if (kline.value || showGrid.value) return
  emit("close")
}

onMounted(async () => {
  window.addEventListener("keydown", onEsc)
  loading.value = true
  error.value = ""
  try {
    const [m, cat] = await Promise.all([getMembers(props.code, "cn_etf"), getScreeners()])
    members.value = m.members
    screeners.value = cat.screeners
    frequencies.value = cat.frequencies
    if (cat.screeners.length) conditions.value = [makeCondition(cat.screeners[0].name)]
  } catch {
    error.value = "加载失败"
  } finally {
    loading.value = false
  }
})
onBeforeUnmount(() => window.removeEventListener("keydown", onEsc))
</script>

<template>
  <div class="fixed inset-0 z-40 flex flex-col bg-white">
    <!-- Header -->
    <header class="flex items-center gap-2 border-b border-gray-200 px-3 py-2 md:gap-4 md:px-5 md:py-3">
      <h2 class="min-w-0 truncate text-base font-semibold text-gray-800 md:text-lg">
        {{ name || code }}<span class="ml-1.5 text-sm font-normal text-gray-400 md:ml-2">{{ code }}</span>
      </h2>
      <div class="ml-auto flex items-center gap-1.5 md:gap-2">
        <button v-if="hasRun" type="button" class="rounded-md px-2 py-1.5 text-sm text-gray-500 hover:bg-gray-100" @click="clearFilter">清除</button>
        <button type="button" class="inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-blue-700" @click="showFilter = true">
          <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M3 4h18M6 12h12M10 20h4" /></svg>
          筛选
        </button>
        <button v-if="members.length" type="button" :disabled="!batchItems.length" class="rounded-md border border-gray-300 bg-white px-3 py-1.5 text-sm font-medium text-gray-700 hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40" @click="showGrid = true">批量看图</button>
        <button type="button" class="flex h-9 w-9 items-center justify-center rounded text-gray-400 hover:bg-gray-100 hover:text-gray-600" @click="emit('close')">✕</button>
      </div>
    </header>

    <!-- Body -->
    <div class="min-h-0 flex-1 overflow-auto">
      <p v-if="loading" class="py-20 text-center text-sm text-gray-400">加载中…</p>
      <p v-else-if="error" class="py-20 text-center text-sm text-red-600">{{ error }}</p>
      <p v-else-if="!members.length" class="py-20 text-center text-sm text-gray-400">暂无成分股数据。</p>

      <!-- Screening results: score matrix (one column per indicator x period) -->
      <section v-else-if="hasRun" class="p-3 md:p-4">
        <p v-if="runError" class="mb-3 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">{{ runError }}</p>
        <div class="flex items-baseline gap-2 pb-2 text-sm text-gray-500">
          <span>命中 <strong class="text-gray-900">{{ rows.length }}</strong> 只 · {{ columnGroups.length }} 指标 · {{ leafColumns.length }} 条件</span>
          <span v-if="loadingKeys.length">· 加载中…</span>
        </div>
        <div class="overflow-x-auto rounded-xl border border-gray-200 bg-white shadow-sm">
          <table class="w-full text-left text-sm" :class="[tableClass, cellPadClass]">
            <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500">
              <tr>
                <th rowspan="2" class="px-4 py-3 align-bottom font-medium" :class="firstColHeadClass">代码</th>
                <th rowspan="2" class="px-4 py-3 align-bottom font-medium">名称</th>
                <th v-for="g in columnGroups" :key="g.screener" :colspan="g.leaves.length" class="border-l border-gray-200 px-4 py-2 text-center font-semibold normal-case text-gray-600">{{ g.label }}</th>
              </tr>
              <tr>
                <template v-for="l in leafColumns" :key="l.key">
                  <th class="px-4 py-2 font-medium" :class="groupStartKeys.has(l.key) ? 'border-l border-gray-200' : ''">
                    <button type="button" class="inline-flex items-center gap-1 uppercase hover:text-gray-700" @click="toggleSort(l.key)">
                      {{ l.label }}
                      <span v-if="sortKey === l.key" class="text-gray-400">{{ sortDir === "desc" ? "↓" : "↑" }}</span>
                      <span v-if="loadingKeys.includes(l.key)" class="ml-1 text-gray-300">…</span>
                    </button>
                  </th>
                </template>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in sortedRows" :key="row.code" class="border-b border-gray-100 hover:bg-gray-50">
                <td class="px-4 py-2 font-mono text-gray-900" :class="firstColCellClass">{{ row.code }}</td>
                <td class="px-4 py-2">
                  <button type="button" class="text-blue-600 hover:text-blue-800 hover:underline" @click="openKline(row.code, row.name)">{{ row.name }}</button>
                </td>
                <td v-for="l in leafColumns" :key="l.key" class="px-4 py-2 text-gray-900" :class="groupStartKeys.has(l.key) ? 'border-l border-gray-200' : ''">
                  <span v-if="row.scores[l.key] !== undefined" :class="scoreColor(row.scores[l.key])" class="font-medium">{{ formatScore(row.scores[l.key]) }}</span>
                  <span v-else-if="loadingKeys.includes(l.key)" class="text-gray-300">…</span>
                  <span v-else class="text-gray-300">—</span>
                </td>
              </tr>
              <tr v-if="!rows.length">
                <td :colspan="leafColumns.length + 2" class="px-4 py-10 text-center text-sm text-gray-400">{{ loadingKeys.length ? "加载中…" : "没有同时满足所有条件的成分股。" }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- No filter: holdings list (code/name) -->
      <ul v-else class="divide-y divide-gray-100">
        <li v-for="(m, i) in members" :key="m.code">
          <button type="button" class="flex w-full items-center gap-3 px-5 py-2.5 text-left text-sm transition hover:bg-gray-50" :title="`查看 ${m.name} K线`" @click="openKline(m.code, m.name)">
            <span class="w-6 shrink-0 text-right text-xs tabular-nums text-gray-300">{{ i + 1 }}</span>
            <span class="w-28 shrink-0 font-mono text-gray-700">{{ m.code }}</span>
            <span class="min-w-0 flex-1 truncate text-gray-900">{{ m.name }}</span>
          </button>
        </li>
      </ul>
    </div>

    <!-- Condition builder: multi-indicator, per-indicator period (mirrors EtfView) -->
    <div v-if="showFilter" class="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/40 p-4 sm:items-center" @click.self="showFilter = false">
      <div class="w-full max-w-lg rounded-xl bg-white shadow-xl sm:max-w-2xl lg:max-w-3xl">
        <header class="flex items-center justify-between border-b border-gray-100 px-5 py-3">
          <h3 class="text-base font-semibold text-gray-900">指标筛选</h3>
          <button type="button" class="rounded-md p-1 text-gray-400 hover:bg-gray-100 hover:text-gray-600" @click="showFilter = false">✕</button>
        </header>

        <div class="max-h-[70vh] space-y-6 overflow-y-auto px-5 py-4">
          <div>
            <div class="flex items-center justify-between gap-2">
              <h4 class="text-sm font-semibold text-gray-700">筛选条件</h4>
              <button type="button" class="inline-flex items-center gap-1 rounded-md border border-blue-600 px-2.5 py-1 text-xs font-medium text-blue-600 transition hover:bg-blue-50" @click="addCondition">+ 指标</button>
            </div>
            <p class="mt-2 text-xs text-gray-400">对当前 {{ members.length }} 只成分股运行；列表只显示同时满足所有条件的。</p>

            <div class="mt-3 space-y-3">
              <div v-for="(c, ci) in conditions" :key="c.id">
                <div class="flex items-center gap-2 px-1 py-1.5">
                  <span class="text-xs tabular-nums text-gray-300">{{ ci + 1 }}</span>
                  <select :value="c.screener" class="flex-1 rounded-md border border-gray-300 px-2 py-1.5 text-sm focus:border-blue-500 focus:outline-none" @change="changeScreener(c, ($event.target as HTMLSelectElement).value)">
                    <option v-for="s in screeners" :key="s.name" :value="s.name">{{ s.label }}</option>
                  </select>
                  <button type="button" :disabled="conditions.length === 1" class="rounded-md p-1 text-gray-400 transition hover:bg-gray-200 hover:text-gray-600 disabled:cursor-not-allowed disabled:opacity-40" title="删除指标" @click="removeCondition(c.id)">
                    <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" /></svg>
                  </button>
                </div>
                <div class="space-y-1.5 pl-5">
                  <div v-for="p in c.periods" :key="p.id" class="flex flex-wrap items-center gap-x-3 gap-y-2 px-1 py-1.5 sm:flex-nowrap">
                    <select v-if="!isMultiFreq(c.screener)" v-model="p.freq" class="shrink-0 rounded-md border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:outline-none">
                      <option v-for="f in frequencies" :key="f.value" :value="f.value">{{ f.label }}</option>
                    </select>
                    <span v-else class="shrink-0 rounded-md bg-gray-100 px-2 py-1 text-sm text-gray-500" title="该指标使用固定的多周期组合，无需选择周期">{{ multiFreqLabel(c.screener) }}</span>
                    <template v-for="param in screenerParams(c.screener)" :key="param.name">
                      <label class="flex shrink-0 items-center gap-1 text-xs text-gray-600">
                        <span class="whitespace-nowrap">{{ param.label }}</span>
                        <select v-if="param.type === 'enum'" v-model="p.params[param.name]" class="rounded-md border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:outline-none">
                          <option v-for="opt in param.options || []" :key="String(opt.value)" :value="opt.value">{{ opt.label }}</option>
                        </select>
                        <input v-else v-model.number="p.params[param.name]" type="number" placeholder="不限" :min="param.min ?? undefined" :max="param.max ?? undefined" :step="param.type === 'float' ? 'any' : 1" class="w-20 rounded-md border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:outline-none" />
                      </label>
                    </template>
                    <button type="button" :disabled="c.periods.length === 1" class="ml-auto rounded-md p-1 text-gray-400 transition hover:bg-gray-200 hover:text-gray-600 disabled:cursor-not-allowed disabled:opacity-40" title="删除周期" @click="removePeriod(c, p.id)">
                      <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" /></svg>
                    </button>
                  </div>
                  <button type="button" class="text-xs font-medium text-blue-600 transition hover:text-blue-700" @click="addPeriod(c)">+ 周期</button>
                </div>
              </div>
            </div>
          </div>
        </div>

        <footer class="flex justify-end gap-2 border-t border-gray-100 px-5 py-3">
          <button type="button" class="rounded-md border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 transition hover:bg-gray-50" @click="showFilter = false">取消</button>
          <button type="button" :disabled="running" class="rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-gray-300" @click="run">{{ running ? "筛选中..." : "运行筛选" }}</button>
        </footer>
      </div>
    </div>

    <!-- Child chart dialogs stack on top (z-50); we stay open underneath. -->
    <KlineModal v-if="kline" :symbol="kline.code" :name="kline.name" market="cn_stock" @close="kline = null" />
    <KlineGridModal v-if="showGrid" :title="`${name || code} 成分`" :items="batchItems.map((m) => ({ code: m.code, name: m.name, market: 'cn_stock' }))" @close="showGrid = false" />
  </div>
</template>
