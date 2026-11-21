<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from "vue"
import { type Instrument, type InstrumentType, listInstrumentPage } from "../api/instruments"
import {
  type TrendMeta,
  type TrendReportResponse,
  type TrendSummarizer,
  TrendRequestError,
  getTrendMeta,
  getTrendReport,
} from "../api/trendInsight"
import { listAgentPresets } from "../api/trendAgents"
import AgentPresetsPanel from "../components/trendInsight/AgentPresetsPanel.vue"
import { INSTRUMENT_TYPE_LABELS } from "../utils/instrumentCode"
import {
  FALLBACK_REASON_LABELS,
  IDENTITY_LABELS,
  RESERVED_TREND_CODES,
  type RetryScope,
  SUMMARIZER_LABELS,
  SUMMARY_SOURCE_LABELS,
  TREND_DIRECTION_LABELS,
  TREND_DIVERGENCE_LABELS,
  TREND_MARKET_OPTIONS,
  TREND_STRENGTH_LABELS,
  formatCell,
  formatDuration,
  indicatorLabel,
  isReservedTrendCode,
  labelOf,
  marketLabel,
  recentColumnLabel,
  recentRows,
  remainingSeconds,
  retryBlocks,
  AGENT_REASON_LABELS,
  AUTO_SUMMARIZER,
  type FormSummarizer,
  autoSummarizerLabel,
  effectiveSummarizer,
} from "../utils/trendInsight"

// 趋势小结: one instrument's trend brief (GET /trend-insight/{code}). Read-only; the server decides
// which summarizers (and agent presets) the caller may use -- this page only offers what /meta sends.

const MAX_RECENT = 15
const SEARCH_DELAY_MS = 250
const SEARCH_PAGE_SIZE = 20
const AGENT_HINT_AFTER_S = 10

const meta = shallowRef<TrendMeta | null>(null)
const metaError = ref("")

const code = ref("")
const market = ref("")
const profile = ref("")
const summarizer = ref<FormSummarizer>(AUTO_SUMMARIZER)
const providerId = ref<number | "">("")
const agentId = ref("")
const recent = ref(5)

/** The exact conditions one request was sent with; a result is always shown with its own. */
interface QuerySnapshot {
  readonly code: string
  readonly type: InstrumentType | null
  readonly ownName: string
  readonly market: string
  readonly profile: string
  /** As chosen (`auto`: no summarizer sent) ... */
  readonly summarizer: FormSummarizer
  /** ... and what that runs (`auto` resolved through meta's default). */
  readonly runs: string
  readonly providerId: number | null
  readonly agentId: string
  readonly recent: number
}

interface ShownResult {
  readonly query: QuerySnapshot
  readonly report: TrendReportResponse
  /** Kept after the user cancelled a newer request: it is the previous result, not this form's. */
  readonly stale: boolean
}

const result = shallowRef<ShownResult | null>(null)
const error = ref("")
const loading = ref(false)
const elapsed = ref(0)
/** The request in flight (null while resolving the 自选 match or idle). */
const running = shallowRef<QuerySnapshot | null>(null)

let controller: AbortController | null = null
let elapsedTimer: ReturnType<typeof setInterval> | null = null

// ---- own 自选 candidates, bound to the query they answer ------------------------------------

type SearchStatus = "idle" | "pending" | "done" | "error"
const candidates = shallowRef<Instrument[]>([])
/** The input (trimmed) that `candidates` / `searchStatus` belong to. */
const searchKey = ref("")
const searchStatus = ref<SearchStatus>("idle")
let searchTimer: ReturnType<typeof setTimeout> | null = null
let searchController: AbortController | null = null
let inflight: { key: string; signal: AbortSignal; promise: Promise<void> } | null = null

const inputKey = computed(() => code.value.trim())

watch(inputKey, (key) => {
  if (searchTimer) clearTimeout(searchTimer)
  searchTimer = null
  if (key === searchKey.value) return
  searchController?.abort()
  inflight = null
  searchKey.value = key
  candidates.value = []
  searchStatus.value = "idle"
  if (key) searchTimer = setTimeout(() => void searchFor(key), SEARCH_DELAY_MS)
})

/** Look the key up among the caller's own instruments (one lookup per key at a time). */
function searchFor(key: string): Promise<void> {
  if (inflight?.key === key) return inflight.promise
  searchController?.abort()
  const ac = new AbortController()
  searchController = ac
  searchKey.value = key
  searchStatus.value = "pending"
  const current: Promise<void> = (async () => {
    try {
      const page = await listInstrumentPage({ q: key, sort: "relevance", page_size: SEARCH_PAGE_SIZE }, ac.signal)
      if (!ac.signal.aborted && searchKey.value === key) {
        candidates.value = page.items
        searchStatus.value = "done"
      }
    } catch {
      if (!ac.signal.aborted && searchKey.value === key) {
        candidates.value = []
        searchStatus.value = "error"
      }
    } finally {
      if (inflight?.key === key && inflight.signal === ac.signal) inflight = null
    }
  })()
  inflight = { key, signal: ac.signal, promise: current }
  return current
}

const recordKey = (r: Instrument) => `${r.type}:${r.code}`

/** Own rows whose code is exactly the typed one (only once the lookup for this input is done). */
const exactMatches = computed(() => {
  if (searchStatus.value !== "done" || searchKey.value !== inputKey.value) return []
  const c = inputKey.value.toUpperCase()
  return c ? candidates.value.filter((i) => i.code.toUpperCase() === c) : []
})

/** The confirmed own row (`type:code`); several rows of one code need an explicit choice. */
const ownChoice = ref("")

watch(exactMatches, (rows) => {
  if (rows.length === 1) ownChoice.value = recordKey(rows[0])
  else if (!rows.some((r) => recordKey(r) === ownChoice.value)) ownChoice.value = ""
})

const chosenRecord = computed(() => exactMatches.value.find((r) => recordKey(r) === ownChoice.value) ?? null)

// ---- meta-driven choices --------------------------------------------------------------------

const summarizerOptions = computed(() => [
  { value: AUTO_SUMMARIZER, label: autoSummarizerLabel(meta.value?.default_summarizer) },
  ...(meta.value?.summarizers ?? ["rules"]).map((value) => ({ value, label: labelOf(SUMMARIZER_LABELS, value) })),
])
/** What the current choice runs (the automatic one resolved through meta's default). */
const runs = computed(() => effectiveSummarizer(summarizer.value, meta.value?.default_summarizer))
const usableAgents = computed(() => (meta.value?.agents ?? []).filter((p) => p.enabled))
const providers = computed(() => meta.value?.providers ?? [])

async function loadMeta(initial: boolean): Promise<void> {
  try {
    meta.value = await getTrendMeta()
    metaError.value = ""
    if (initial) profile.value = meta.value.profiles[0]?.name ?? ""
    const preferred = meta.value.default_agent_id
    if (initial || !usableAgents.value.some((p) => p.id === agentId.value)) {
      agentId.value = usableAgents.value.find((p) => p.id === preferred)?.id ?? usableAgents.value[0]?.id ?? ""
    }
  } catch (err) {
    metaError.value = err instanceof Error ? err.message : "加载选项失败"
  }
}

// The Agent 预设 tab exists only for agent admins -- the server says so, nothing is hardcoded here.
const activeTab = ref<"report" | "agents">("report")
const agentAdmin = ref(false)

onMounted(async () => {
  void listAgentPresets()
    .then((listing) => {
      agentAdmin.value = listing.admin
    })
    .catch(() => {
      agentAdmin.value = false
    })
  await loadMeta(true)
})

watch(summarizerOptions, (options) => {
  if (!options.some((o) => o.value === summarizer.value)) summarizer.value = AUTO_SUMMARIZER
})

// ---- 503 retry window (absolute deadline, per congested phase) ------------------------------

const retry = shallowRef<{ until: number; scope: RetryScope } | null>(null)
const now = ref(Date.now())
let retryTimer: ReturnType<typeof setInterval> | null = null

const retryLeft = computed(() => (retry.value ? remainingSeconds(retry.value.until, now.value) : 0))
const retryBlocked = computed(
  () => retry.value !== null && retryLeft.value > 0 && retryBlocks(retry.value.scope, runs.value),
)

function stopRetry(): void {
  if (retryTimer) clearInterval(retryTimer)
  retryTimer = null
}

function startRetry(seconds: number, scope: RetryScope): void {
  stopRetry()
  now.value = Date.now()
  retry.value = { until: now.value + seconds * 1000, scope }
  retryTimer = setInterval(() => {
    now.value = Date.now()
    if (retryLeft.value === 0) {
      retry.value = null
      stopRetry()
    }
  }, 500)
}

function onVisible(): void {
  now.value = Date.now()
}

// ---- request --------------------------------------------------------------------------------

const canSubmit = computed(
  () =>
    !loading.value &&
    !retryBlocked.value &&
    inputKey.value !== "" &&
    (summarizer.value !== "agent" || agentId.value !== ""),
)

class FormProblem extends Error {}

function stopElapsed(): void {
  if (elapsedTimer) clearInterval(elapsedTimer)
  elapsedTimer = null
}

/** Settle the current input into the code (and type) to request, finishing the 自选 lookup first. */
async function resolveTarget(signal: AbortSignal): Promise<{ code: string; type: InstrumentType | null; ownName: string }> {
  const key = inputKey.value
  if (searchTimer) clearTimeout(searchTimer)
  searchTimer = null
  if (searchKey.value !== key || searchStatus.value !== "done") await searchFor(key)
  if (signal.aborted) throw new TrendRequestError("已取消", null, null, { cancelled: true })
  if (searchKey.value !== key) throw new FormProblem("输入已改变，请重新提交")

  let target: { code: string; type: InstrumentType | null; ownName: string }
  if (searchStatus.value === "error") {
    if (!market.value) {
      throw new FormProblem("自选查询失败，无法确认标的类型；请重试，或选择显式市场后按代码分析")
    }
    target = { code: key, type: null, ownName: "" }
  } else if (exactMatches.value.length > 1 && !chosenRecord.value) {
    throw new FormProblem("该代码在自选中有多种类型，请先在「自选类型」中确认")
  } else if (chosenRecord.value) {
    // Code and type both come from the one own row, never pieced together from the form.
    const r = chosenRecord.value
    target = { code: r.code, type: r.type, ownName: r.name }
  } else {
    target = { code: key, type: null, ownName: "" }
  }
  // Typed by hand, any spelling of a reserved segment is refused; an own row's canonical spelling
  // passes unless it is the literal segment (the only one the backend routes elsewhere).
  if (isReservedTrendCode(target.code) && (target.type === null || RESERVED_TREND_CODES.includes(target.code))) {
    throw new FormProblem(
      `代码「${target.code}」与系统保留路径冲突，不能按此写法查询；请从自选候选中选择该标的（带类型）`,
    )
  }
  return target
}

async function run(): Promise<void> {
  if (!canSubmit.value) return
  const previous = result.value
  const ac = new AbortController()
  controller = ac
  loading.value = true
  error.value = ""
  result.value = null
  running.value = null
  const started = Date.now()
  elapsed.value = 0
  stopElapsed()
  elapsedTimer = setInterval(() => {
    elapsed.value = (Date.now() - started) / 1000
  }, 1000)
  try {
    const target = await resolveTarget(ac.signal)
    const sum = summarizer.value
    const query: QuerySnapshot = Object.freeze({
      ...target,
      market: market.value,
      profile: profile.value,
      summarizer: sum,
      runs: runs.value,
      // Only an explicit API model takes a provider; the agent and the automatic choice never do.
      providerId: sum === "llm" && providerId.value !== "" ? providerId.value : null,
      agentId: sum === "agent" ? agentId.value : "",
      recent: recent.value,
    })
    running.value = query
    const data = await getTrendReport(
      query.code,
      {
        profile: query.profile || undefined,
        summarizer: query.summarizer === AUTO_SUMMARIZER ? undefined : (query.summarizer as TrendSummarizer),
        provider_id: query.providerId ?? undefined,
        agent_id: query.agentId || undefined,
        recent: query.recent,
        type: query.type ?? undefined,
        market: query.market || undefined,
      },
      ac.signal,
      query.runs,
    )
    if (controller === ac) result.value = Object.freeze({ query, report: data, stale: false })
  } catch (err) {
    if (controller !== ac) return
    if (err instanceof TrendRequestError && err.cancelled) {
      // A cancelled request keeps the previous result, marked as such.
      result.value = previous ? Object.freeze({ ...previous, stale: true }) : null
    } else if (err instanceof TrendRequestError) {
      error.value = err.message
      if (err.retryAfter) startRetry(err.retryAfter, err.retryScope)
    } else if (err instanceof FormProblem) {
      error.value = err.message
      result.value = previous
    } else {
      error.value = "请求失败"
    }
  } finally {
    if (controller === ac) {
      controller = null
      loading.value = false
      running.value = null
      stopElapsed()
    }
  }
}

function cancel(): void {
  controller?.abort()
}

onMounted(() => document.addEventListener("visibilitychange", onVisible))

onBeforeUnmount(() => {
  document.removeEventListener("visibilitychange", onVisible)
  controller?.abort()
  searchController?.abort()
  if (searchTimer) clearTimeout(searchTimer)
  stopElapsed()
  stopRetry()
})

// ---- presentation ---------------------------------------------------------------------------

const report = computed(() => result.value?.report ?? null)
const shownQuery = computed(() => result.value?.query ?? null)
const brief = computed(() => report.value?.brief ?? null)
const labels = computed(() => brief.value?.labels ?? null)
const reasons = computed(() => {
  const r = labels.value?.reasons
  return Array.isArray(r) ? r.filter((x): x is string => typeof x === "string" && x !== "") : []
})
const latestRows = computed(() =>
  Object.entries(brief.value?.latest ?? {}).map(([key, v]) => ({ key, label: indicatorLabel(key), ...v })),
)
const recentTable = computed(() => recentRows(brief.value?.recent))
const summary = computed(() => report.value?.summary ?? null)

/** The form no longer matches the shown result's conditions. */
const formDiffers = computed(() => {
  const q = shownQuery.value
  if (!q) return false
  const sum = summarizer.value
  return (
    inputKey.value.toUpperCase() !== q.code.toUpperCase() ||
    market.value !== q.market ||
    profile.value !== q.profile ||
    sum !== q.summarizer ||
    (sum === "llm" && (providerId.value === "" ? null : providerId.value) !== q.providerId) ||
    (sum === "agent" && agentId.value !== q.agentId) ||
    recent.value !== q.recent
  )
})

function providerName(id: number | null): string {
  if (id === null) return "默认预设"
  return providers.value.find((p) => p.id === id)?.name ?? `#${id}`
}

function agentName(id: string): string {
  return usableAgents.value.find((p) => p.id === id)?.label || id
}

const DIRECTION_TONE: Record<string, string> = {
  up: "bg-red-50 text-red-700 border-red-200",
  down: "bg-green-50 text-green-700 border-green-200",
}
const SOURCE_TONE: Record<string, string> = {
  rules: "bg-gray-100 text-gray-700",
  llm: "bg-blue-50 text-blue-700",
  agent: "bg-purple-50 text-purple-700",
  rules_fallback: "bg-amber-50 text-amber-800",
}

function tone(table: Record<string, string>, key: string, fallback: string): string {
  return Object.hasOwn(table, key) ? table[key] : fallback
}

function pctText(pct: number | null | undefined, n: number | null | undefined): string {
  if (pct === null || pct === undefined) return "—"
  return n ? `${pct}（近 ${n} 根）` : String(pct)
}
</script>

<template>
  <div class="max-w-6xl">
    <header class="mb-4">
      <h2 class="text-lg font-semibold text-gray-900">趋势小结</h2>
      <p class="mt-1 text-sm text-gray-500">
        按趋势口径计算单个标的的方向、强弱与背离，并给出摘要。默认由 agent 讨论撰写（没有可用的 agent 预设时为规则模板）；
        agent 讨论与 API 模型只引用简报中的数字，校验不通过时回退为规则模板。
      </p>
    </header>

    <div v-if="agentAdmin" class="mb-4 flex gap-1 border-b border-gray-200">
      <button
        type="button"
        class="-mb-px border-b-2 px-4 py-2 text-sm font-medium"
        :class="
          activeTab === 'report' ? 'border-blue-600 text-blue-700' : 'border-transparent text-gray-500 hover:text-gray-700'
        "
        @click="activeTab = 'report'"
      >
        趋势小结
      </button>
      <button
        type="button"
        class="-mb-px border-b-2 px-4 py-2 text-sm font-medium"
        :class="
          activeTab === 'agents' ? 'border-blue-600 text-blue-700' : 'border-transparent text-gray-500 hover:text-gray-700'
        "
        @click="activeTab = 'agents'"
      >
        Agent 预设
      </button>
    </div>

    <AgentPresetsPanel v-if="agentAdmin && activeTab === 'agents'" @changed="loadMeta(false)" />

    <div v-show="activeTab === 'report'">
    <p v-if="metaError" class="mb-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">{{ metaError }}</p>

    <form class="mb-6 rounded-md border border-gray-200 bg-white p-4" @submit.prevent="run">
      <!-- Frozen while a request runs: the result must match the conditions it was asked with. -->
      <fieldset :disabled="loading" class="grid grid-cols-1 gap-4 disabled:opacity-70 sm:grid-cols-2 lg:grid-cols-4">
        <label class="block">
          <span class="text-sm text-gray-600">标的代码</span>
          <input
            v-model="code"
            type="text"
            list="trend-insight-candidates"
            maxlength="32"
            required
            placeholder="代码或名称，可从自选中选"
            autocomplete="off"
            class="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          />
          <datalist id="trend-insight-candidates">
            <option v-for="c in candidates" :key="`${c.type}:${c.code}`" :value="c.code">
              {{ c.name }} · {{ INSTRUMENT_TYPE_LABELS[c.type] ?? c.type }}
            </option>
          </datalist>
          <span v-if="!inputKey" class="mt-1 block text-xs text-gray-400">&nbsp;</span>
          <span v-else-if="searchKey !== inputKey || searchStatus === 'idle' || searchStatus === 'pending'" class="mt-1 block text-xs text-gray-400">
            正在查找自选…（提交时会先等查找完成）
          </span>
          <span v-else-if="searchStatus === 'error'" class="mt-1 block text-xs text-amber-700">
            自选查询失败：可重试，或选择显式市场后按代码分析
          </span>
          <span v-else-if="chosenRecord" class="mt-1 block text-xs text-gray-500">
            自选：{{ chosenRecord.name }}（{{ chosenRecord.code }} · {{ INSTRUMENT_TYPE_LABELS[chosenRecord.type] ?? chosenRecord.type }}）
          </span>
          <span v-else-if="exactMatches.length > 1" class="mt-1 block text-xs text-amber-700">
            自选中有多种类型，请在右侧确认
          </span>
          <span v-else class="mt-1 block text-xs text-gray-400">不在自选中：按代码分析</span>
        </label>

        <label v-if="exactMatches.length > 1" class="block">
          <span class="text-sm text-gray-600">自选类型</span>
          <select
            v-model="ownChoice"
            required
            class="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          >
            <option value="" disabled>请确认类型</option>
            <option v-for="r in exactMatches" :key="recordKey(r)" :value="recordKey(r)">
              {{ INSTRUMENT_TYPE_LABELS[r.type] ?? r.type }} · {{ r.name }}
            </option>
          </select>
        </label>

        <label class="block">
          <span class="text-sm text-gray-600">市场</span>
          <select
            v-model="market"
            class="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          >
            <option v-for="m in TREND_MARKET_OPTIONS" :key="m.value" :value="m.value">{{ m.label }}</option>
          </select>
          <span v-if="market" class="mt-1 block text-xs text-amber-700">
            显式市场：只作取数路由提示，结果身份可能为 unverified
          </span>
        </label>

        <label class="block">
          <span class="text-sm text-gray-600">口径</span>
          <select
            v-model="profile"
            class="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          >
            <option v-for="p in meta?.profiles ?? []" :key="p.name" :value="p.name">
              {{ p.label }}（{{ p.freq }}）
            </option>
          </select>
        </label>

        <label class="block">
          <span class="text-sm text-gray-600">摘要方式</span>
          <select
            v-model="summarizer"
            class="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          >
            <option v-for="s in summarizerOptions" :key="s.value" :value="s.value">{{ s.label }}</option>
          </select>
        </label>

        <label v-if="summarizer === 'llm'" class="block">
          <span class="text-sm text-gray-600">API 模型预设</span>
          <select
            v-model="providerId"
            class="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          >
            <option value="">默认预设</option>
            <option v-for="p in providers" :key="p.id" :value="p.id" :disabled="!p.enabled">
              {{ p.name }}{{ p.enabled ? "" : "（已停用）" }}
            </option>
          </select>
        </label>

        <label v-if="summarizer === 'agent'" class="block">
          <span class="text-sm text-gray-600">agent 预设</span>
          <select
            v-model="agentId"
            required
            class="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          >
            <option v-if="usableAgents.length === 0" value="">（无可用预设）</option>
            <option v-for="p in usableAgents" :key="p.id" :value="p.id">
              {{ p.label || p.id }}{{ (p.members ?? 1) > 1 ? `（${p.members} 成员）` : "" }}
            </option>
          </select>
        </label>
        <p v-if="meta?.default_reason && summarizer === AUTO_SUMMARIZER" class="block self-end text-xs text-gray-400">
          自动未使用 agent：{{ labelOf(AGENT_REASON_LABELS, meta.default_reason) }}
        </p>

        <label class="block">
          <span class="text-sm text-gray-600">近期根数（1-{{ MAX_RECENT }}）</span>
          <input
            v-model.number="recent"
            type="number"
            min="1"
            :max="MAX_RECENT"
            step="1"
            required
            class="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          />
        </label>
      </fieldset>

      <div class="mt-4 flex flex-wrap items-center gap-3">
        <button
          type="submit"
          :disabled="!canSubmit"
          class="rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {{ loading ? "分析中…" : retryBlocked ? `${retryLeft} 秒后可重试` : "分析" }}
        </button>
        <button
          v-if="loading"
          type="button"
          class="rounded-md border border-gray-300 px-4 py-2 text-sm text-gray-600 hover:bg-gray-50"
          @click="cancel"
        >
          取消
        </button>
        <span v-if="loading" class="text-sm text-gray-500" aria-live="polite">
          已耗时 {{ formatDuration(elapsed) }}
          <template v-if="!running"> · 正在确认自选标的</template>
          <template v-else-if="running.runs === 'agent' && elapsed >= AGENT_HINT_AFTER_S">
            · agent 讨论通常需要一到数分钟，请耐心等待（取消只停止等待，服务端讨论会继续到结束）
          </template>
          <template v-else-if="running.runs === 'llm'"> · 正在等待 API 模型摘要</template>
        </span>
        <span v-else-if="retry && retryLeft > 0 && !retryBlocked" class="text-xs text-amber-700">
          {{ labelOf(SUMMARIZER_LABELS, retry.scope) }}摘要繁忙，{{ retryLeft }} 秒后可再用；当前方式可直接提交
        </span>
        <span v-else-if="retryBlocked && retry?.scope !== 'all'" class="text-xs text-amber-700">
          可改用其他摘要方式立即提交
        </span>
      </div>
    </form>

    <p v-if="error" class="mb-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700" role="alert">
      {{ error }}
    </p>

    <div v-if="!report && !loading && !error" class="rounded-md border border-dashed border-gray-300 p-8 text-center text-sm text-gray-400">
      输入标的代码后点击「分析」
    </div>

    <div v-if="report && shownQuery" class="space-y-4">
      <!-- the conditions this result answers -->
      <section
        :class="[
          'rounded-md border px-4 py-2 text-xs',
          result?.stale || formDiffers ? 'border-amber-300 bg-amber-50 text-amber-800' : 'border-gray-200 bg-gray-50 text-gray-600',
        ]"
      >
        <span v-if="result?.stale" class="mr-2 font-medium">上次结果（新的请求已取消）</span>
        <span v-else-if="formDiffers" class="mr-2 font-medium">表单已修改，下方仍是此前查询的结果</span>
        查询条件：{{ shownQuery.code }}{{ shownQuery.type ? ` · ${INSTRUMENT_TYPE_LABELS[shownQuery.type] ?? shownQuery.type}` : "" }}
        · 市场 {{ shownQuery.market ? marketLabel(shownQuery.market) : "自动" }}
        · 口径 {{ shownQuery.profile || "默认" }}
        · 摘要 {{ shownQuery.summarizer === AUTO_SUMMARIZER ? autoSummarizerLabel(shownQuery.runs) : labelOf(SUMMARIZER_LABELS, shownQuery.summarizer) }}
        <template v-if="shownQuery.summarizer === 'llm'"> · {{ providerName(shownQuery.providerId) }}</template>
        <template v-if="shownQuery.summarizer === 'agent'"> · 预设 {{ agentName(shownQuery.agentId) }}</template>
        · 近期 {{ shownQuery.recent }} 根
      </section>

      <!-- subject -->
      <section class="rounded-md border border-gray-200 bg-white p-4">
        <div class="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <h3 class="text-base font-semibold text-gray-900">{{ report.name || report.code }}</h3>
          <span class="font-mono text-sm text-gray-500">{{ report.code }}</span>
          <span class="text-sm text-gray-500">截至 {{ brief?.as_of ?? "—" }}</span>
          <span class="text-sm text-gray-500">市场 {{ marketLabel(report.market) }}</span>
          <span class="text-sm text-gray-500">口径 {{ brief?.profile ?? "—" }}</span>
          <span class="text-sm text-gray-500">用 {{ report.bars_used }} 根</span>
          <span
            :class="[
              'rounded border px-2 py-0.5 text-xs',
              report.identity === 'verified'
                ? 'border-green-200 bg-green-50 text-green-700'
                : 'border-amber-300 bg-amber-50 text-amber-800',
            ]"
          >
            {{ labelOf(IDENTITY_LABELS, report.identity) }}
          </span>
        </div>
        <p
          v-if="report.identity !== 'verified'"
          class="mt-2 rounded bg-amber-50 px-3 py-2 text-xs text-amber-800"
        >
          数据来源无法证明品种与所选市场一致，请核对名称与走势后再使用：{{ report.identity_note || "未说明" }}
        </p>
        <p v-if="report.status === 'insufficient'" class="mt-2 text-xs text-gray-500">
          历史数据不足，方向无法判定。
        </p>
        <p v-if="report.error" class="mt-2 text-xs text-red-600">{{ report.error }}</p>

        <div v-if="labels" class="mt-3 flex flex-wrap gap-2 text-sm">
          <span :class="['rounded border px-2 py-0.5', tone(DIRECTION_TONE, labels.direction, 'border-gray-200 bg-gray-50 text-gray-700')]">
            方向 {{ labelOf(TREND_DIRECTION_LABELS, labels.direction) }}
          </span>
          <span class="rounded border border-gray-200 bg-gray-50 px-2 py-0.5 text-gray-700">
            强弱 {{ labelOf(TREND_STRENGTH_LABELS, labels.strength) }}
          </span>
          <span
            :class="[
              'rounded border px-2 py-0.5',
              labels.divergence === 'bearish' || labels.divergence === 'bullish'
                ? 'border-amber-300 bg-amber-50 text-amber-800'
                : 'border-gray-200 bg-gray-50 text-gray-700',
            ]"
          >
            背离 {{ labelOf(TREND_DIVERGENCE_LABELS, labels.divergence) }}
          </span>
          <!-- false also covers "not comparable" (unknown previous/this direction): never claim "unchanged". -->
          <span
            v-if="labels.direction !== 'unknown' && labels.direction_changed === true"
            class="rounded border border-blue-300 bg-blue-50 px-2 py-0.5 text-blue-700"
          >
            方向刚改变
          </span>
          <span v-if="labels.regime_bars != null" class="rounded border border-gray-200 bg-gray-50 px-2 py-0.5 text-gray-500">
            短期同侧 {{ labels.regime_bars }} 根
          </span>
        </div>
        <ul v-if="reasons.length" class="mt-3 list-disc space-y-0.5 pl-5 text-xs text-gray-600">
          <li v-for="(r, i) in reasons" :key="i">{{ r }}</li>
        </ul>
      </section>

      <!-- summary -->
      <section v-if="summary" class="rounded-md border border-gray-200 bg-white p-4">
        <div class="flex flex-wrap items-center gap-2">
          <h3 class="text-sm font-medium text-gray-700">摘要</h3>
          <span :class="['rounded px-2 py-0.5 text-xs', tone(SOURCE_TONE, summary.source, 'bg-gray-100 text-gray-700')]">
            {{ labelOf(SUMMARY_SOURCE_LABELS, summary.source) }}
          </span>
          <span v-if="summary.model" class="text-xs text-gray-400">{{ summary.model }}</span>
        </div>
        <p v-if="summary.fallback_reason" class="mt-2 rounded bg-amber-50 px-3 py-2 text-xs text-amber-800">
          已回退为规则模板：{{ labelOf(FALLBACK_REASON_LABELS, summary.fallback_reason) }}（{{ summary.fallback_reason }}）
          <template v-if="summary.fallback_detail">：{{ labelOf(AGENT_REASON_LABELS, summary.fallback_detail) }}</template>
        </p>
        <p class="mt-3 text-base font-medium text-gray-900">{{ summary.headline }}</p>
        <p class="mt-2 whitespace-pre-line text-sm leading-6 text-gray-700">{{ summary.text }}</p>
        <div v-if="summary.dissent" class="mt-3 rounded border border-purple-200 bg-purple-50 p-3">
          <h4 class="text-xs font-medium text-purple-800">分歧意见</h4>
          <p class="mt-1 whitespace-pre-line text-sm text-purple-900">{{ summary.dissent }}</p>
        </div>
      </section>

      <!-- latest -->
      <section v-if="latestRows.length" class="rounded-md border border-gray-200 bg-white p-4">
        <h3 class="mb-2 text-sm font-medium text-gray-700">最新指标</h3>
        <div class="overflow-x-auto">
          <table class="min-w-full text-sm">
            <thead class="text-left text-xs text-gray-500">
              <tr>
                <th class="py-1 pr-4 font-normal">指标</th>
                <th class="py-1 pr-4 text-right font-normal">值</th>
                <th class="py-1 pr-4 text-right font-normal">分位</th>
                <th class="py-1 pr-4 text-right font-normal">变化</th>
                <th class="py-1 pr-4 text-right font-normal">同号根数</th>
                <th class="py-1 font-normal">覆盖</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in latestRows" :key="row.key" class="border-t border-gray-100">
                <td class="py-1 pr-4 text-gray-700">{{ row.label }}</td>
                <td class="py-1 pr-4 text-right font-mono">{{ formatCell(row.value) }}</td>
                <td class="py-1 pr-4 text-right font-mono">{{ pctText(row.pct, row.pct_n) }}</td>
                <td class="py-1 pr-4 text-right font-mono">{{ formatCell(row.chg) }}</td>
                <td class="py-1 pr-4 text-right font-mono">{{ formatCell(row.streak) }}</td>
                <td class="py-1 text-xs text-gray-500">{{ brief?.coverage?.[row.key] ?? "—" }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- recent -->
      <section v-if="recentTable.rows.length" class="rounded-md border border-gray-200 bg-white p-4">
        <h3 class="mb-2 text-sm font-medium text-gray-700">近期（新 → 旧）</h3>
        <div class="overflow-x-auto">
          <table class="min-w-full text-sm">
            <thead class="text-left text-xs text-gray-500">
              <tr>
                <th
                  v-for="(col, ci) in recentTable.columns"
                  :key="col"
                  :class="['whitespace-nowrap py-1 pr-4 font-normal', ci === 0 ? '' : 'text-right']"
                >
                  {{ recentColumnLabel(col) }}
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, ri) in recentTable.rows" :key="ri" class="border-t border-gray-100">
                <td
                  v-for="(cell, ci) in row"
                  :key="ci"
                  :class="['whitespace-nowrap py-1 pr-4 font-mono', ci === 0 ? '' : 'text-right']"
                >
                  {{ formatCell(cell) }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </div>
    </div>
  </div>
</template>
