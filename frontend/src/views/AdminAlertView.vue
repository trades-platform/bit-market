<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue"
import { AxiosError } from "axios"
import type { RouteLocationRaw } from "vue-router"
import {
  type Alert,
  type AlertFilterOptions,
  type AlertTarget,
  type AlertTaskOption,
  type InstrumentTarget,
  alertFrequency,
  alertTargets,
  batchDeleteAlerts,
  getAlertFilterOptions,
  instrumentTargets,
  isCashTarget,
  clearReadAlerts,
  deleteAlert,
  markAlertRead,
  markAllAlertsRead,
  pollAlerts,
} from "../api/alerts"
import { type InstrumentType } from "../api/instruments"
import { type JobHitField } from "../api/scheduledJobs"
import ConstituentDialog from "../components/chart/ConstituentDialog.vue"
import KlineGridModal from "../components/chart/KlineGridModal.vue"
import KlineModal from "../components/chart/KlineModal.vue"
import { ALL_INTERVALS } from "../components/chart/intervals"
import { formatLocalDateTime } from "../utils/datetime"
import { futuresMarket } from "../utils/futures"
import { strategyDetailRoute } from "../utils/strategyRoutes"
import {
  SUMMARY_SOURCE_LABELS,
  TREND_DIRECTION_LABELS,
  TREND_DIVERGENCE_LABELS,
  TREND_STRENGTH_LABELS,
} from "../utils/trendInsight"

const alerts = ref<Alert[]>([])
const loading = ref(false)
const error = ref("")
const unreadOnly = ref(false)
const busy = ref(false)

// Per-job field declarations, keyed by job_name. Empty until the scheduler meta
// resolves, which the feed does not wait for -- see loadHitFields.
const hitFields = ref<Record<string, JobHitField[]>>({})
// Known alerting job types (name -> human label) from scheduler + strategy meta.
const jobTypeLabels = ref<Record<string, string>>({ momentum_strategy: "动量策略" })
// Stored distinct job types / named tasks / frequencies across all alerts.
const serverFilterOptions = ref<AlertFilterOptions>({
  job_names: [],
  tasks: [],
  frequencies: [],
  job_types: [],
  strategy_ids: [],
})
// Ids of the strategies that still exist: a strategy alert links to its strategy only then.
const strategyIds = ref<Set<number>>(new Set())

// Alerts expanded to their per-target breakdown. Collapsed by default: the feed
// is for triaging across alerts, and a 15-member scan expanded inline would push
// the next alert off screen.
const expanded = ref(new Set<number>())
// The target whose chart dialog is open, or null. The feed never renders a chart
// itself -- the overlay layers above it and closing returns to this same list.
const chartTarget = ref<AlertTarget | null>(null)
// The alert whose chart wall is open, or null. Reading an alert is about the
// shapes, and stepping through one dialog at a time makes them impossible to
// compare; the wall shows every match at once.
const wallAlert = ref<Alert | null>(null)
// The ETF whose holdings are being browsed, or null. This dialog stacks above
// both the wall and the single chart, so whichever is underneath is told via
// `overlay-open` to leave Escape alone -- one press then peels only this.
const constituentOf = ref<{ code: string; name: string } | null>(null)

// Format a Date as a `datetime-local` value ("YYYY-MM-DDTHH:mm") in local time.
function toLocalInput(d: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0")
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}` +
    `T${pad(d.getHours())}:${pad(d.getMinutes())}`
  )
}
function todayStart(): string {
  const d = new Date()
  d.setHours(0, 0, 0, 0)
  return toLocalInput(d)
}

// Time-range & attribute filters.
// Defaults: from today 00:00 with an open upper bound ("") so clicking 刷新
// always picks up newly generated alerts without freezing at page-open time.
const startLocal = ref(todayStart())
const endLocal = ref("")
const jobNameFilter = ref("")
const taskNameFilter = ref("")
const frequencyFilter = ref("")
const keywordFilter = ref("")
let loadSeq = 0
let keywordTimer: ReturnType<typeof setTimeout> | null = null

// Auto-refresh preferences (persisted in localStorage) and lightweight ETag state.
const AUTO_REFRESH_STORAGE_KEY = "alerts.autoRefresh"
type AutoRefreshIntervalSec = 15 | 30 | 60
const AUTO_REFRESH_INTERVALS: { value: AutoRefreshIntervalSec; label: string }[] = [
  { value: 15, label: "15秒" },
  { value: 30, label: "30秒" },
  { value: 60, label: "60秒" },
]

function loadAutoRefreshPrefs(): { enabled: boolean; intervalSec: AutoRefreshIntervalSec } {
  try {
    const raw = localStorage.getItem(AUTO_REFRESH_STORAGE_KEY)
    if (raw) {
      const parsed = JSON.parse(raw) as { enabled?: unknown; intervalSec?: unknown }
      const sec =
        parsed.intervalSec === 15 || parsed.intervalSec === 30 || parsed.intervalSec === 60
          ? parsed.intervalSec
          : 30
      return { enabled: parsed.enabled === true, intervalSec: sec }
    }
  } catch {
    // Ignore corrupt localStorage entries and use defaults.
  }
  return { enabled: false, intervalSec: 30 }
}

const initialAutoPrefs = loadAutoRefreshPrefs()
const autoRefreshEnabled = ref(initialAutoPrefs.enabled)
const autoRefreshIntervalSec = ref<AutoRefreshIntervalSec>(initialAutoPrefs.intervalSec)
const lastRefreshedTime = ref("")
const newAlertToast = ref<{ count: number; time: string } | null>(null)
const highlightedIds = ref<Set<number>>(new Set())

let lastEtag = ""
let knownMaxId: number | null = null
let autoRefreshTimer: ReturnType<typeof setTimeout> | null = null
let toastTimer: ReturnType<typeof setTimeout> | null = null
let highlightTimer: ReturnType<typeof setTimeout> | null = null

function persistAutoRefreshPrefs(): void {
  try {
    localStorage.setItem(
      AUTO_REFRESH_STORAGE_KEY,
      JSON.stringify({
        enabled: autoRefreshEnabled.value,
        intervalSec: autoRefreshIntervalSec.value,
      }),
    )
  } catch {
    // Ignore storage quota / privacy errors.
  }
}

function formatHMS(d: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0")
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

function isHighlighted(id: number): boolean {
  return highlightedIds.value.has(id)
}

function triggerNewAlertFeedback(freshIds: number[], nowStr: string): void {
  newAlertToast.value = { count: freshIds.length, time: nowStr }
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = setTimeout(() => {
    newAlertToast.value = null
    toastTimer = null
  }, 6000)

  const next = new Set(highlightedIds.value)
  for (const id of freshIds) next.add(id)
  highlightedIds.value = next
  if (highlightTimer) clearTimeout(highlightTimer)
  highlightTimer = setTimeout(() => {
    highlightedIds.value = new Set()
    highlightTimer = null
  }, 5000)
}

function describeError(err: unknown, fallback: string): string {
  if (err instanceof AxiosError) {
    const detail = err.response?.data?.detail
    if (typeof detail === "string") return detail
  }
  return fallback
}

/** Convert a `datetime-local` value (local time) to a UTC ISO string. */
function toIso(local: string): string | undefined {
  if (!local) return undefined
  const d = new Date(local)
  return Number.isNaN(d.getTime()) ? undefined : d.toISOString()
}

const hasActiveFilter = computed(
  () =>
    unreadOnly.value ||
    jobNameFilter.value !== "" ||
    taskNameFilter.value !== "" ||
    frequencyFilter.value !== "" ||
    keywordFilter.value.trim() !== "",
)

const jobTypeOptions = computed(() => {
  const names = new Set<string>(Object.keys(jobTypeLabels.value))
  for (const jn of serverFilterOptions.value.job_names) if (jn) names.add(jn)
  for (const a of alerts.value) if (a.job_name) names.add(a.job_name)
  if (jobNameFilter.value) names.add(jobNameFilter.value)

  return [...names]
    .map((name) => {
      const label = jobTypeLabels.value[name]
      return { value: name, label: label ? `${label} (${name})` : name }
    })
    .sort((a, b) => a.label.localeCompare(b.label, "zh-CN"))
})

const allKnownTasks = computed<AlertTaskOption[]>(() => {
  const byKey = new Map<string, AlertTaskOption>()
  for (const t of serverFilterOptions.value.tasks) {
    if (t.job_display_name) byKey.set(`${t.job_name ?? ""}\u0000${t.job_display_name}`, t)
  }
  for (const a of alerts.value) {
    if (a.job_display_name) {
      byKey.set(`${a.job_name ?? ""}\u0000${a.job_display_name}`, {
        job_name: a.job_name,
        job_display_name: a.job_display_name,
      })
    }
  }
  return [...byKey.values()]
})

const taskNameOptions = computed(() => {
  const scoped = jobNameFilter.value
    ? allKnownTasks.value.filter((t) => t.job_name === jobNameFilter.value)
    : allKnownTasks.value
  const names = [...new Set(scoped.map((t) => t.job_display_name))].sort((a, b) =>
    a.localeCompare(b, "zh-CN"),
  )
  const options = names.map((name) => ({ value: name, label: name }))
  if (taskNameFilter.value && !names.includes(taskNameFilter.value)) {
    options.push({ value: taskNameFilter.value, label: `${taskNameFilter.value}（无匹配）` })
  }
  return options
})

const frequencyOptions = computed(() => {
  const seen = new Set<string>()
  const options: { value: string; label: string }[] = []
  for (const iv of ALL_INTERVALS) {
    seen.add(iv.value)
    options.push({ value: iv.value, label: iv.label })
  }
  const extra = new Set<string>(serverFilterOptions.value.frequencies)
  for (const a of alerts.value) {
    const f = frequencyOf(a)
    if (f) extra.add(f)
  }
  if (frequencyFilter.value) extra.add(frequencyFilter.value)
  for (const f of [...extra].sort()) {
    if (!seen.has(f)) options.push({ value: f, label: freqLabel(f) })
  }
  return options
})

function stopAutoRefreshTimer(): void {
  if (autoRefreshTimer) {
    clearTimeout(autoRefreshTimer)
    autoRefreshTimer = null
  }
}

function scheduleNextAutoRefresh(): void {
  stopAutoRefreshTimer()
  if (!autoRefreshEnabled.value) return
  if (typeof document !== "undefined" && document.visibilityState === "hidden") return
  autoRefreshTimer = setTimeout(() => {
    autoRefreshTimer = null
    void runAutoRefreshTick()
  }, autoRefreshIntervalSec.value * 1000)
}

async function runAutoRefreshTick(): Promise<void> {
  if (!autoRefreshEnabled.value) return
  if (typeof document !== "undefined" && document.visibilityState === "hidden") return
  if (!loading.value && !busy.value && !endLocal.value) {
    await load({ silent: true, keepBaseline: true })
  }
  scheduleNextAutoRefresh()
}

function toggleAutoRefresh(): void {
  autoRefreshEnabled.value = !autoRefreshEnabled.value
  persistAutoRefreshPrefs()
  if (autoRefreshEnabled.value) {
    scheduleNextAutoRefresh()
  } else {
    stopAutoRefreshTimer()
  }
}

function onAutoRefreshIntervalChange(): void {
  persistAutoRefreshPrefs()
  if (autoRefreshEnabled.value) {
    scheduleNextAutoRefresh()
  }
}

function onVisibilityChange(): void {
  if (!autoRefreshEnabled.value) return
  if (document.visibilityState === "hidden") {
    stopAutoRefreshTimer()
  } else {
    void runAutoRefreshTick()
  }
}

async function load(opts?: { silent?: boolean; keepBaseline?: boolean }): Promise<void> {
  const silent = opts?.silent === true
  const keepBaseline = opts?.keepBaseline === true
  if (!silent && keywordTimer) {
    clearTimeout(keywordTimer)
    keywordTimer = null
  }
  if (!keepBaseline) {
    lastEtag = ""
    knownMaxId = null
  }
  const seq = ++loadSeq
  if (!silent) {
    loading.value = true
    error.value = ""
  }
  try {
    const res = await pollAlerts({
      unreadOnly: unreadOnly.value,
      start: toIso(startLocal.value),
      end: toIso(endLocal.value),
      jobName: jobNameFilter.value || undefined,
      jobDisplayName: taskNameFilter.value || undefined,
      frequency: frequencyFilter.value || undefined,
      q: keywordFilter.value.trim() || undefined,
      limit: 200,
      ifNoneMatch: silent && lastEtag ? lastEtag : undefined,
    })
    if (seq !== loadSeq) return
    const nowStr = formatHMS(new Date())
    lastRefreshedTime.value = nowStr
    if (res.etag) lastEtag = res.etag
    if (res.notModified) return

    const data = res.alerts
    if (silent && knownMaxId !== null) {
      const freshIds = data.filter((a) => a.id > knownMaxId!).map((a) => a.id)
      if (freshIds.length > 0) {
        triggerNewAlertFeedback(freshIds, nowStr)
        void loadFilterOptions()
      }
    }
    const batchMax = data.reduce((m, a) => Math.max(m, a.id), 0)
    knownMaxId = knownMaxId === null ? batchMax : Math.max(knownMaxId, batchMax)
    alerts.value = data
    if (silent) error.value = ""
  } catch (err) {
    if (seq !== loadSeq) return
    if (!silent) {
      error.value = describeError(err, "加载告警失败")
    }
  } finally {
    if (!silent && seq === loadSeq) loading.value = false
    if (!silent && autoRefreshEnabled.value) scheduleNextAutoRefresh()
  }
}

async function loadFilterOptions(): Promise<void> {
  try {
    const data = await getAlertFilterOptions()
    serverFilterOptions.value = data
    const fields: Record<string, JobHitField[]> = {}
    const labels: Record<string, string> = { momentum_strategy: "动量策略" }
    for (const jt of data.job_types) {
      fields[jt.name] = jt.hit_fields
      if (jt.alerting) labels[jt.name] = jt.label
    }
    hitFields.value = fields
    jobTypeLabels.value = labels
    strategyIds.value = new Set(data.strategy_ids)
  } catch {
    // Best-effort: feed and fallback target columns still render without metadata.
  }
}

function clearTimeRange(): void {
  startLocal.value = ""
  endLocal.value = ""
  void load()
}

function resetFilters(): void {
  startLocal.value = todayStart()
  endLocal.value = ""
  jobNameFilter.value = ""
  taskNameFilter.value = ""
  frequencyFilter.value = ""
  keywordFilter.value = ""
  unreadOnly.value = false
  void load()
}

async function refreshAll(): Promise<void> {
  await load({ keepBaseline: true })
  void loadFilterOptions()
}

function onJobTypeChange(): void {
  if (
    jobNameFilter.value &&
    taskNameFilter.value &&
    !allKnownTasks.value.some(
      (t) => t.job_name === jobNameFilter.value && t.job_display_name === taskNameFilter.value,
    )
  ) {
    taskNameFilter.value = ""
  }
  void load()
}

function onKeywordInput(): void {
  if (keywordTimer) clearTimeout(keywordTimer)
  keywordTimer = setTimeout(() => {
    keywordTimer = null
    void load()
  }, 250)
}

const unreadCount = computed(() => alerts.value.filter((a) => a.read_at === null).length)

const selectedIds = ref<Set<number>>(new Set())

function isSelected(id: number): boolean {
  return selectedIds.value.has(id)
}

function toggleSelect(id: number): void {
  const next = new Set(selectedIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selectedIds.value = next
}

const selectedCount = computed(() => selectedIds.value.size)
const allSelected = computed(
  () => alerts.value.length > 0 && alerts.value.every((a) => selectedIds.value.has(a.id)),
)
const someSelected = computed(() => selectedCount.value > 0 && !allSelected.value)

function toggleSelectAll(): void {
  selectedIds.value = allSelected.value
    ? new Set()
    : new Set(alerts.value.map((a) => a.id))
}

// Prune selection and expanded rows when the visible feed changes so batch
// actions never operate on hidden alerts.
watch(
  () => alerts.value.map((a) => a.id).join(","),
  () => {
    const present = new Set(alerts.value.map((a) => a.id))
    let selChanged = false
    const nextSelected = new Set<number>()
    for (const id of selectedIds.value) {
      if (present.has(id)) nextSelected.add(id)
      else selChanged = true
    }
    if (selChanged) selectedIds.value = nextSelected

    let expChanged = false
    const nextExpanded = new Set<number>()
    for (const id of expanded.value) {
      if (present.has(id)) nextExpanded.add(id)
      else expChanged = true
    }
    if (expChanged) expanded.value = nextExpanded
  },
)

function jobLabel(a: Alert): string {
  return a.job_display_name || a.job_name || (a.job_id != null ? `任务 #${a.job_id}` : "（未知任务）")
}

const BAND_LABELS: Record<string, string> = { upper: "上轨", lower: "下轨" }
// Which side of a moving average a streak was counted on. Stored as the job's
// parameter value, which is not what a reader wants to see.
const SIDE_LABELS: Record<string, string> = { below: "下方", above: "上方" }
// Stored label values of the trend brief job (trend_insight_brief), keyed by
// payload key; shared with the 趋势小结 page so both read the same.
const ENUM_LABELS: Record<string, Record<string, string>> = {
  trend: TREND_DIRECTION_LABELS,
  prev_trend: TREND_DIRECTION_LABELS,
  trend_strength: TREND_STRENGTH_LABELS,
  trend_divergence: TREND_DIVERGENCE_LABELS,
  summary_source: SUMMARY_SOURCE_LABELS,
  // ma_cross_candle's matched pattern; mirrors render._ENUM_LABELS["pattern"].
  pattern: { dead_bullish: "死叉后阳线", golden_bearish: "金叉后阴线", any: "叉后反向K线" },
}

// Reuses the chart's interval table so a timeframe reads the same everywhere
// ("1d" -> "日K") instead of this view inventing a second mapping.
const FREQ_LABELS: Record<string, string> = Object.fromEntries(
  ALL_INTERVALS.map((iv) => [iv.value, iv.label]),
)

function freqLabel(freq: string | undefined): string {
  if (!freq) return ""
  return FREQ_LABELS[freq] ?? freq
}

/**
 * `abs` (finite, >= 0) to two decimals exactly as Python's `f"{round(v, 2):.2f}"`:
 * fixed-point at any magnitude (`toFixed` turns to exponent form from 1e21) and
 * half-even on exact binary ties (`toFixed` rounds those away from zero).
 */
function fixed2(abs: number): string {
  if (abs >= 1e21) return `${BigInt(abs).toString()}.00`
  const whole = Math.trunc(abs)
  const eighths = (abs - whole) * 8
  if (Number.isInteger(eighths) && eighths % 2 === 1) {
    const cents = Math.trunc((abs - whole) * 100)
    const even = cents % 2 === 0 ? cents : cents + 1
    return `${BigInt(whole).toString()}.${String(even).padStart(2, "0")}`
  }
  return abs.toFixed(2)
}

function formatValue(key: string, value: unknown): string {
  if (value === null || value === undefined) return "-"
  if (key === "band") return BAND_LABELS[String(value)] ?? String(value)
  if (key === "side") return SIDE_LABELS[String(value)] ?? String(value)
  if (key in ENUM_LABELS) return ENUM_LABELS[key][String(value)] ?? String(value)
  if (typeof value === "number") {
    // Approximate trading days: at most two decimals, no trailing zeros, never "-0".
    if (key === "cross_days") {
      if (!Number.isFinite(value)) return "-"
      const days = value.toFixed(2).replace(/\.?0+$/, "")
      return days === "-0" ? "0" : days
    }
    // Signed percent, ahead of the integer branch: JSON turns 6.0 into 6, which
    // must still read +6.00%, as in the email.
    if (key === "pct_change" || key === "lookback_pct") {
      if (!Number.isFinite(value)) return "-"
      const digits = fixed2(Math.abs(value))
      if (digits === "0.00") return "0.00%"
      return value > 0 ? `+${digits}%` : `-${digits}%`
    }
    if (Number.isInteger(value)) return String(value)
    return value.toFixed(Math.abs(value) < 10 ? 4 : 2)
  }
  return String(value)
}

const PLACEHOLDER = /\{(\w+)\}/g

/**
 * One declared field as it renders for one target.
 *
 * A template is only used when every key it references was recorded: filling a
 * missing key with nothing would strand the literal text around it, so
 * `"MA{ma_period} {ma}"` would render a bare `MA`. An incomplete template falls
 * back to the field's own key, which is what the column is named after anyway.
 * This mirrors the email renderer so both present a declaration identically.
 */
function fieldValue(field: JobHitField, t: AlertTarget): string {
  if (!field.template) return formatValue(field.name, t[field.name])

  const keys = [...field.template.matchAll(PLACEHOLDER)].map((m) => m[1])
  if (!keys.every((k) => t[k] !== undefined)) {
    return formatValue(field.name, t[field.name])
  }
  return field.template
    .replace(PLACEHOLDER, (_m, key: string) =>
      key === "frequency" ? freqLabel(String(t[key])) : formatValue(key, t[key]),
    )
    .trim()
}

// Shown elsewhere on the row, so never repeated inside a target's fields.
const HANDLED_KEYS = new Set([
  "code",
  "type",
  "name",
  // Chart routing (see marketFor), not a value to show.
  "market",
  "frequency",
  "job_name",
  "job_display_name",
])

/**
 * %B tinted by where price sits relative to the bands, on the four ranges
 * `tui/bollinger.py::percent_b_color` defines: broke the lower band, lower half,
 * upper half, at or over the upper band. The ranges are shared deliberately —
 * the same number meaning different things in two clients would be worse than
 * no colour at all.
 *
 * The TUI's hex values are not reused: they are tuned for a dark panel and its
 * green and blue sit near a 2:1 contrast ratio on this view's white background.
 * These are the palette's 600-level equivalents, same hues and same ordering.
 */
function percentBClass(value: unknown): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return ""
  if (value < 0) return "text-emerald-600"
  if (value < 0.5) return "text-blue-600"
  if (value < 0.95) return "text-amber-600"
  return "text-red-600"
}

interface TargetCell {
  text: string
  class: string
}

interface TargetTable {
  /** Fields identical across every target, lifted out of the rows. */
  shared: { label: string; value: string }[]
  columns: JobHitField[]
  rows: { target: AlertTarget; cells: TargetCell[] }[]
}

/** The columns an alert's targets are rendered under.
 *
 * A declared field becomes a column when at least one target recorded it, so
 * the column set is a property of the alert rather than of each target and the
 * values stay under their own headers. This is the rule the email renderer's
 * `_columns` applies; the two reading one declaration but disagreeing on the
 * columns it yields would re-create the duplication that declaration removed.
 *
 * When no declaration is available — the job is no longer registered, never
 * declared one, or the declarations have not loaded yet — the keys the targets
 * recorded are used instead, so an alert that outlives its job stays readable.
 * A derived column is a declaration with no template, which `fieldValue` already
 * renders as the bare value, so both paths need only one branch here.
 */
function columnsFor(a: Alert, targets: AlertTarget[]): JobHitField[] {
  const declared = hitFields.value[a.job_name ?? ""]
  if (declared?.length) {
    return declared.filter((f) => targets.some((t) => t[f.name] !== undefined))
  }
  const keys: string[] = []
  for (const t of targets) {
    for (const k of Object.keys(t)) {
      if (!HANDLED_KEYS.has(k) && !keys.includes(k)) keys.push(k)
    }
  }
  return keys.map((k) => ({ name: k, label: k, template: "" }))
}

/** The whole per-target table for one alert.
 *
 * Built in one pass so the columns are derived once: deriving them inside the
 * row loop would repeat the work per instrument and leave the template holding
 * several calls that have to agree.
 *
 * A field whose value is the same on every row carries no per-instrument
 * information, so it is shown once above the table instead. Rendered strings are
 * compared rather than raw values because that is what the reader sees. With a
 * single target every field is trivially constant, so hoisting is skipped —
 * otherwise the table would be emptied of exactly the alert it was showing.
 */
function targetTable(a: Alert): TargetTable {
  const targets = targetsOf(a)
  const all = columnsFor(a, targets)
  const rendered = new Map(
    all.map((f) => [f.name, targets.map((t) => fieldValue(f, t))]),
  )

  const constant = (name: string) => {
    const values = rendered.get(name) ?? []
    return values.every((v) => v === values[0])
  }
  const hoist = targets.length > 1
  const shared = hoist
    ? all
        .filter((f) => constant(f.name))
        .map((f) => ({ label: f.label, value: rendered.get(f.name)![0] }))
    : []
  const columns = hoist ? all.filter((f) => !constant(f.name)) : all

  return {
    shared,
    columns,
    rows: targets.map((t, i) => ({
      target: t,
      cells: columns.map((f) => ({
        // A target that did not record the field leaves the cell empty rather
        // than sliding the rest of its values under the wrong headers.
        text: t[f.name] === undefined ? "" : rendered.get(f.name)![i],
        class: f.name === "percent_b" ? percentBClass(t[f.name]) : "",
      })),
    })),
  }
}

function targetsOf(a: Alert): AlertTarget[] {
  return alertTargets(a.payload)
}

function frequencyOf(a: Alert): string | undefined {
  return alertFrequency(a.payload)
}

function isExpanded(a: Alert): boolean {
  return expanded.value.has(a.id)
}

function toggleExpanded(a: Alert): void {
  const next = new Set(expanded.value)
  if (!next.delete(a.id)) next.add(a.id)
  expanded.value = next
}

/**
 * The data domain a job recorded on the hit (`market`, e.g. a board's domain,
 * which cannot be derived from the code) wins. Otherwise futures must be pinned
 * to their nanhua domain (the bare `futures` type is not a valid market and the
 * chart endpoint rejects it), and everything else -- including a legacy target
 * that records no type at all -- uses default routing, which an empty string
 * leaves to the endpoint.
 */
function marketFor(t: AlertTarget): string {
  if (typeof t.market === "string" && t.market !== "") return t.market
  return t.type === "futures" ? futuresMarket(t.code) : ""
}

function chartType(t: AlertTarget): InstrumentType | undefined {
  return t.type ? (t.type as InstrumentType) : undefined
}

/** A target as `code 名称`, or just the code when no name was recorded. */
function targetLabel(t: AlertTarget): string {
  return t.name ? `${t.code} ${t.name}` : t.code
}

/** The instrument type shared by every match, or undefined if they disagree.
 *
 * The wall applies this to the whole grid, so a wrong value would offer 加入分组
 * or 成分股 for instruments of another type. Every universe a job can target is
 * in practice one type -- a group is constrained to its own type in the CRUD
 * layer, `scope_type` filters on it, a single `code` is one instrument -- but
 * these targets come from a *stored* payload rather than from the group as it
 * stands now, a hand-written `codes` list is unconstrained, and targets recorded
 * before the type was carried have none. Withholding the type costs nothing: the
 * charts still render, only the type-specific controls stay hidden.
 */
function wallType(targets: InstrumentTarget[]): InstrumentType | undefined {
  const types = new Set(targets.map((t) => t.type))
  return types.size === 1 ? chartType(targets[0]) : undefined
}

// Cash rows are shown in the table but never put on the wall or used for its type.
const wallTargets = computed(() => (wallAlert.value ? instrumentTargets(wallAlert.value.payload) : []))

/**
 * A row's identity. Instruments are unique by type and code; the two cash rows (目标现金 / 实际现金)
 * share `cash:CASH`, so their name tells them apart.
 */
function rowKey(t: AlertTarget): string {
  return isCashTarget(t) ? `cash:${t.code}:${t.name ?? ""}` : `${t.type ?? ""}:${t.code}`
}

function instrumentCount(a: Alert): number {
  return instrumentTargets(a.payload).length
}

function notesOf(a: Alert): string[] {
  const notes = a.payload.notes
  return Array.isArray(notes) ? notes.filter((n): n is string => typeof n === "string") : []
}

/** The strategy detail page for a strategy alert whose strategy still exists, else null. */
function strategyLink(a: Alert): RouteLocationRaw | null {
  const id = a.payload.strategy_id
  return typeof id === "number" && strategyIds.value.has(id) ? strategyDetailRoute(id) : null
}
const wallItems = computed(() =>
  wallTargets.value.map((t) => ({
    code: t.code,
    name: t.name ?? "",
    market: marketFor(t),
  })),
)

/** One-line human summary of an alert payload. */
function summarize(a: Alert): string {
  const p = a.payload
  if (typeof p.headline === "string" && p.headline.trim()) return p.headline
  const targets = alertTargets(p)
  if (Array.isArray(p.matched)) {
    const listed = targets.map(targetLabel).join("、")
    return `分组命中 ${p.matched_count ?? targets.length}/${p.scanned ?? "?"}：${listed}`
  }
  if (targets.length === 1) {
    const t = targets[0]
    const parts = [targetLabel(t)]
    if (t.streak != null) parts.push(`连续 ${t.streak} 根`)
    if (t.close != null && t.ma != null) parts.push(`收 ${t.close} / MA ${t.ma}`)
    return parts.join("，")
  }
  // Fallback: compact JSON without the job-identity keys.
  const { job_name, job_display_name, ...rest } = p
  void job_name
  void job_display_name
  return JSON.stringify(rest)
}

async function onMarkRead(a: Alert): Promise<void> {
  if (a.read_at !== null) return
  try {
    const updated = await markAlertRead(a.id)
    a.read_at = updated.read_at
  } catch (err) {
    error.value = describeError(err, "标记已读失败")
  }
}

async function onMarkAllRead(): Promise<void> {
  busy.value = true
  try {
    await markAllAlertsRead()
    await load()
  } catch (err) {
    error.value = describeError(err, "全部标记已读失败")
  } finally {
    busy.value = false
  }
}

async function onClearRead(): Promise<void> {
  if (!window.confirm("确认删除所有已读告警？")) return
  busy.value = true
  try {
    await clearReadAlerts()
    await load()
    void loadFilterOptions()
  } catch (err) {
    error.value = describeError(err, "清除已读失败")
  } finally {
    busy.value = false
  }
}

async function onBatchDelete(): Promise<void> {
  const ids = alerts.value.filter((a) => selectedIds.value.has(a.id)).map((a) => a.id)
  if (ids.length === 0) return
  if (!window.confirm(`确认删除选中的 ${ids.length} 条告警记录？`)) return
  const wasAtLimit = alerts.value.length >= 200
  busy.value = true
  error.value = ""
  try {
    await batchDeleteAlerts(ids)
    selectedIds.value = new Set()
    if (wasAtLimit) {
      await load()
    } else {
      const removed = new Set(ids)
      alerts.value = alerts.value.filter((a) => !removed.has(a.id))
    }
    void loadFilterOptions()
  } catch (err) {
    error.value = describeError(err, "批量删除失败")
  } finally {
    busy.value = false
  }
}

async function onDelete(a: Alert): Promise<void> {
  try {
    await deleteAlert(a.id)
    alerts.value = alerts.value.filter((x) => x.id !== a.id)
    void loadFilterOptions()
  } catch (err) {
    error.value = describeError(err, "删除失败")
  }
}

function toggleUnreadOnly(): void {
  unreadOnly.value = !unreadOnly.value
  void load()
}

onMounted(async () => {
  document.addEventListener("visibilitychange", onVisibilityChange)
  // Sequence metadata after the primary feed fetch so HTTP/1.1 reuses one
  // established keep-alive connection instead of opening parallel TCP sockets.
  await load()
  void loadFilterOptions()
})

onBeforeUnmount(() => {
  document.removeEventListener("visibilitychange", onVisibilityChange)
  if (keywordTimer) clearTimeout(keywordTimer)
  stopAutoRefreshTimer()
  if (toastTimer) clearTimeout(toastTimer)
  if (highlightTimer) clearTimeout(highlightTimer)
})
</script>

<template>
  <section class="space-y-4">
    <div class="space-y-3 rounded-lg border border-gray-200 bg-gray-50/60 p-3">
      <div class="flex flex-wrap items-end gap-3">
        <label class="flex flex-col text-xs font-medium text-gray-500">
          起始时间
          <input
            v-model="startLocal"
            type="datetime-local"
            class="mt-1 rounded-md border border-gray-300 bg-white px-2 py-1 text-sm text-gray-900"
          />
        </label>
        <label class="flex flex-col text-xs font-medium text-gray-500">
          结束时间
          <input
            v-model="endLocal"
            type="datetime-local"
            class="mt-1 rounded-md border border-gray-300 bg-white px-2 py-1 text-sm text-gray-900"
          />
        </label>
        <label class="flex flex-col text-xs font-medium text-gray-500">
          任务类型
          <select
            v-model="jobNameFilter"
            class="mt-1 min-w-36 rounded-md border border-gray-300 bg-white px-2 py-1.5 text-sm text-gray-900"
            @change="onJobTypeChange"
          >
            <option value="">全部类型</option>
            <option v-for="opt in jobTypeOptions" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
        </label>
        <label class="flex flex-col text-xs font-medium text-gray-500">
          任务名称
          <select
            v-model="taskNameFilter"
            class="mt-1 min-w-40 max-w-60 rounded-md border border-gray-300 bg-white px-2 py-1.5 text-sm text-gray-900"
            @change="() => load()"
          >
            <option value="">全部任务</option>
            <option v-for="opt in taskNameOptions" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
        </label>
        <label class="flex flex-col text-xs font-medium text-gray-500">
          K线周期
          <select
            v-model="frequencyFilter"
            class="mt-1 min-w-28 rounded-md border border-gray-300 bg-white px-2 py-1.5 text-sm text-gray-900"
            @change="() => load()"
          >
            <option value="">全部周期</option>
            <option v-for="opt in frequencyOptions" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
        </label>
        <label class="flex min-w-52 flex-1 flex-col text-xs font-medium text-gray-500">
          关键词
          <input
            v-model="keywordFilter"
            type="search"
            placeholder="搜索代码 / 名称 / 任务 / 内容…"
            class="mt-1 rounded-md border border-gray-300 bg-white px-2.5 py-1 text-sm text-gray-900 placeholder:text-gray-400"
            @input="onKeywordInput"
            @keyup.enter="() => load()"
          />
        </label>
        <div class="flex flex-wrap items-center gap-2">
          <button
            type="button"
            class="rounded-md bg-blue-600 px-4 py-1.5 text-sm font-medium text-white hover:bg-blue-700"
            @click="() => load()"
          >
            应用
          </button>
          <button
            v-if="startLocal || endLocal"
            type="button"
            class="rounded-md border border-gray-300 bg-white px-3 py-1.5 text-sm text-gray-700 hover:bg-gray-50"
            @click="clearTimeRange"
          >
            不限时间
          </button>
          <button
            type="button"
            class="rounded-md border border-gray-300 bg-white px-3 py-1.5 text-sm text-gray-700 hover:bg-gray-50"
            @click="resetFilters"
          >
            重置
          </button>
        </div>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2 border-t border-gray-200/80 pt-2.5">
        <div class="flex flex-wrap items-center gap-2 text-xs text-gray-500">
          <span>
            共 <strong class="text-gray-800">{{ alerts.length }}</strong> 条{{
              alerts.length >= 200 ? "（仅显示最新 200 条）" : ""
            }}
          </span>
          <span
            v-if="unreadCount > 0"
            class="inline-flex items-center rounded-full bg-blue-600 px-2 py-0.5 text-xs font-medium text-white"
          >
            {{ unreadCount }} 未读
          </span>
          <span v-if="lastRefreshedTime" class="text-gray-400">
            更新于 {{ lastRefreshedTime }}
          </span>
          <span
            v-if="autoRefreshEnabled && endLocal"
            class="text-amber-600"
            title="指定了固定结束时间时暂停轮询；清空结束时间即可恢复实时追加"
          >
            · 自动刷新已暂停（已设结束时间）
          </span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <button
            type="button"
            :class="[
              'rounded-md border px-3 py-1.5 text-sm transition-colors',
              unreadOnly
                ? 'border-blue-600 bg-white text-blue-700 font-medium'
                : 'border-gray-300 bg-white text-gray-700 hover:bg-gray-50',
            ]"
            @click="toggleUnreadOnly"
          >
            只看未读
          </button>
          <button
            type="button"
            :disabled="busy || unreadCount === 0"
            class="rounded-md border border-gray-300 bg-white px-3 py-1.5 text-sm text-blue-700 hover:bg-blue-50 disabled:opacity-40"
            @click="onMarkAllRead"
          >
            全部标记已读
          </button>
          <button
            type="button"
            :disabled="busy || selectedCount === 0"
            class="rounded-md border border-red-300 bg-white px-3 py-1.5 text-sm text-red-700 hover:bg-red-50 disabled:opacity-40"
            @click="onBatchDelete"
          >
            {{ selectedCount > 0 ? `批量删除（${selectedCount}）` : "批量删除" }}
          </button>
          <button
            type="button"
            :disabled="busy"
            class="rounded-md border border-red-300 bg-white px-3 py-1.5 text-sm text-red-700 hover:bg-red-50 disabled:opacity-40"
            @click="onClearRead"
          >
            清除已读
          </button>
          <div class="inline-flex items-center">
            <button
              type="button"
              :class="[
                'inline-flex items-center gap-1.5 border px-3 py-1.5 text-sm transition-colors',
                autoRefreshEnabled ? 'rounded-l-md' : 'rounded-md',
                autoRefreshEnabled
                  ? 'border-emerald-600 bg-emerald-50 font-medium text-emerald-700'
                  : 'border-gray-300 bg-white text-gray-700 hover:bg-gray-50',
              ]"
              @click="toggleAutoRefresh"
            >
              <span
                :class="[
                  'h-2 w-2 rounded-full',
                  autoRefreshEnabled
                    ? endLocal
                      ? 'bg-amber-500'
                      : 'animate-pulse bg-emerald-500'
                    : 'bg-gray-300',
                ]"
              />
              自动刷新
            </button>
            <select
              v-if="autoRefreshEnabled"
              v-model.number="autoRefreshIntervalSec"
              aria-label="自动刷新间隔"
              class="-ml-px rounded-r-md border border-emerald-600 bg-white px-2 py-1.5 text-sm text-emerald-800 focus:outline-none"
              @change="onAutoRefreshIntervalChange"
            >
              <option v-for="iv in AUTO_REFRESH_INTERVALS" :key="iv.value" :value="iv.value">
                {{ iv.label }}
              </option>
            </select>
          </div>
          <button
            type="button"
            class="rounded-md border border-gray-300 bg-white px-3 py-1.5 text-sm text-gray-700 hover:bg-gray-50"
            @click="refreshAll"
          >
            刷新
          </button>
        </div>
      </div>
    </div>

    <div
      v-if="newAlertToast"
      class="flex items-center justify-between rounded-md border border-emerald-200 bg-emerald-50 px-3 py-2 text-sm text-emerald-800"
    >
      <span>
        刚刚新增 <strong>{{ newAlertToast.count }}</strong> 条告警记录（{{ newAlertToast.time }}）
      </span>
      <button
        type="button"
        class="text-xs font-medium text-emerald-700 hover:underline"
        @click="newAlertToast = null"
      >
        关闭
      </button>
    </div>

    <p v-if="error" class="rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>

    <p v-if="loading" class="py-10 text-center text-sm text-gray-500">加载中…</p>
    <div
      v-else-if="alerts.length === 0"
      class="flex flex-col items-center justify-center gap-2 rounded-lg border border-dashed border-gray-200 py-14 text-center"
    >
      <svg class="h-8 w-8 text-gray-300" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.5">
        <path stroke-linecap="round" stroke-linejoin="round" d="M14.857 17.082a23.848 23.848 0 005.454-1.31A8.967 8.967 0 0118 9.75V9A6 6 0 006 9v.75a8.967 8.967 0 01-2.312 6.022c1.733.64 3.56 1.085 5.455 1.31m5.714 0a24.255 24.255 0 01-5.714 0m5.714 0a3 3 0 11-5.714 0" />
      </svg>
      <template v-if="hasActiveFilter || startLocal || endLocal">
        <p class="text-sm text-gray-500">未找到匹配的告警记录</p>
        <p class="text-xs text-gray-400">可尝试调整筛选条件，或点击「不限时间」扩大查询范围。</p>
      </template>
      <template v-else>
        <p class="text-sm text-gray-500">暂无告警记录</p>
        <p class="text-xs text-gray-400">定时任务命中并配置了 db 通知渠道时，会在此显示。</p>
      </template>
    </div>

    <div v-else class="overflow-hidden rounded-lg border border-gray-200 shadow-sm">
      <table class="min-w-full divide-y divide-gray-200 text-sm">
        <thead class="bg-gray-50 text-left text-xs font-medium uppercase tracking-wide text-gray-500">
          <tr>
            <th class="w-10 px-4 py-2.5 text-center">
              <input
                type="checkbox"
                class="cursor-pointer rounded border-gray-300"
                :checked="allSelected"
                :indeterminate="someSelected"
                :disabled="busy"
                aria-label="全选告警"
                title="全选 / 取消全选"
                @change="toggleSelectAll"
              />
            </th>
            <th class="px-4 py-2.5">时间</th>
            <th class="px-4 py-2.5">任务</th>
            <th class="px-4 py-2.5">内容</th>
            <th class="px-4 py-2.5 text-center">状态</th>
            <th class="px-4 py-2.5 text-right">操作</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-gray-100">
          <template v-for="a in alerts" :key="a.id">
            <tr
              :class="[
                'transition-colors duration-500 hover:bg-gray-50',
                isHighlighted(a.id)
                  ? 'bg-emerald-50/80 ring-1 ring-inset ring-emerald-300'
                  : a.read_at === null
                    ? 'bg-blue-50/40'
                    : '',
              ]"
            >
              <td class="w-10 px-4 py-2.5 text-center">
                <input
                  type="checkbox"
                  class="cursor-pointer rounded border-gray-300"
                  :checked="isSelected(a.id)"
                  :disabled="busy"
                  :aria-label="`选择告警 #${a.id}`"
                  @change="toggleSelect(a.id)"
                />
              </td>
              <td class="whitespace-nowrap px-4 py-2.5 text-gray-500">
                {{ formatLocalDateTime(a.created_at) }}
              </td>
              <td class="px-4 py-2.5">
                <div class="font-medium text-gray-900">{{ jobLabel(a) }}</div>
                <div class="flex flex-wrap items-center gap-1.5 text-xs text-gray-400">
                  <span v-if="a.job_name">{{ a.job_name }}</span>
                  <span
                    v-if="frequencyOf(a)"
                    class="rounded bg-gray-100 px-1.5 py-0.5 font-medium text-gray-600"
                  >
                    {{ freqLabel(frequencyOf(a)) }}
                  </span>
                </div>
              </td>
              <td class="px-4 py-2.5 text-gray-700">
                <button
                  v-if="targetsOf(a).length > 0"
                  type="button"
                  class="flex items-start gap-1.5 text-left hover:text-blue-700"
                  @click="toggleExpanded(a)"
                >
                  <span class="mt-0.5 text-xs text-gray-400">{{ isExpanded(a) ? "▾" : "▸" }}</span>
                  <span>{{ summarize(a) }}</span>
                </button>
                <span v-else>{{ summarize(a) }}</span>
              </td>
              <td class="whitespace-nowrap px-4 py-2.5 text-center">
                <span
                  v-if="a.read_at === null"
                  class="inline-flex items-center gap-1 rounded-full bg-blue-100 px-2 py-0.5 text-xs font-medium text-blue-700"
                >
                  <span class="h-1.5 w-1.5 rounded-full bg-blue-500"></span>未读
                </span>
                <span v-else class="text-xs text-gray-400">已读</span>
              </td>
              <td class="whitespace-nowrap px-4 py-2.5 text-right">
                <button
                  v-if="a.read_at === null"
                  type="button"
                  class="mr-3 text-xs font-medium text-blue-700 hover:underline"
                  @click="onMarkRead(a)"
                >
                  标记已读
                </button>
                <button
                  type="button"
                  class="text-xs font-medium text-red-600 hover:underline"
                  @click="onDelete(a)"
                >
                  删除
                </button>
              </td>
            </tr>
            <tr v-if="isExpanded(a)" :class="a.read_at === null ? 'bg-blue-50/20' : 'bg-gray-50/60'">
              <td colspan="6" class="px-4 py-2">
                <template v-for="tbl in [targetTable(a)]" :key="a.id">
                  <ul v-if="notesOf(a).length" class="mb-1.5 list-disc pl-4 text-xs text-gray-500">
                    <li v-for="note in notesOf(a)" :key="note">{{ note }}</li>
                  </ul>
                  <!-- Fields identical on every row: shown once, not per instrument. -->
                  <div class="mb-1.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
                    <router-link
                      v-if="strategyLink(a)"
                      :to="strategyLink(a)!"
                      class="rounded-md border border-blue-300 bg-white px-2 py-1 font-medium text-blue-700 no-underline hover:bg-blue-50"
                    >
                      查看策略
                    </router-link>
                    <span v-for="f in tbl.shared" :key="f.label">
                      <span class="text-gray-400">{{ f.label }}</span>
                      <span class="ml-1 font-medium text-gray-700">{{ f.value }}</span>
                    </span>
                    <!-- Only worth offering for a comparison: with one match the
                         code in the table already opens that same chart. -->
                    <button
                      v-if="instrumentCount(a) > 1"
                      type="button"
                      class="inline-flex items-center gap-1.5 rounded-md border border-gray-300 bg-white px-2 py-1 font-medium text-gray-700 transition hover:bg-gray-50"
                      @click="wallAlert = a"
                    >
                      <svg class="h-3.5 w-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
                        <path stroke-linecap="round" stroke-linejoin="round" d="M4 5h6v6H4zM14 5h6v6h-6zM4 15h6v4H4zM14 15h6v4h-6z" />
                      </svg>
                      图片墙
                    </button>
                  </div>
                  <div class="overflow-x-auto">
                    <!-- Sized to its content, not stretched: spreading six numeric
                         columns across the full width puts a gap between a code and
                         its own values that is wider than the values themselves. -->
                    <table class="w-auto text-xs">
                      <thead>
                        <tr class="border-b border-gray-200/70 text-gray-400">
                          <th class="py-1 pr-6 text-left font-normal">代码</th>
                          <th
                            v-for="c in tbl.columns"
                            :key="c.name"
                            class="py-1 pl-6 text-right font-normal"
                          >
                            {{ c.label }}
                          </th>
                        </tr>
                      </thead>
                      <tbody class="divide-y divide-gray-200/70">
                        <tr v-for="row in tbl.rows" :key="rowKey(row.target)">
                          <td class="whitespace-nowrap py-1.5 pr-6">
                            <!-- A cash row is not an instrument: no chart link. -->
                            <span v-if="isCashTarget(row.target)" class="font-mono text-sm text-gray-400">
                              {{ row.target.code }}
                            </span>
                            <button
                              v-else
                              type="button"
                              class="font-mono text-sm font-medium text-blue-700 hover:underline"
                              @click="chartTarget = row.target"
                            >
                              {{ row.target.code }}
                            </button>
                            <span v-if="row.target.name" class="ml-2 text-sm text-gray-700">
                              {{ row.target.name }}
                            </span>
                          </td>
                          <td
                            v-for="(cell, i) in row.cells"
                            :key="tbl.columns[i].name"
                            class="whitespace-nowrap py-1.5 pl-6 text-right font-medium tabular-nums"
                            :class="cell.class || 'text-gray-800'"
                          >
                            {{ cell.text }}
                          </td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                </template>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>

    <KlineModal
      v-if="chartTarget"
      :symbol="chartTarget.code"
      :name="chartTarget.name"
      :market="marketFor(chartTarget)"
      :type="chartType(chartTarget)"
      :show-constituents="chartType(chartTarget) === 'etf'"
      :overlay-open="constituentOf !== null"
      @close="chartTarget = null"
      @constituents="constituentOf = { code: chartTarget.code, name: chartTarget.name ?? '' }"
    />

    <KlineGridModal
      v-if="wallAlert"
      :title="`${jobLabel(wallAlert)} · ${formatLocalDateTime(wallAlert.created_at)}`"
      :items="wallItems"
      :type="wallType(wallTargets)"
      :show-constituents="wallType(wallTargets) === 'etf'"
      :overlay-open="constituentOf !== null"
      @close="wallAlert = null"
      @constituents="(it) => (constituentOf = { code: it.code, name: it.name })"
    />

    <!-- Stacks above the wall and the chart; both are told via `overlay-open` to
         yield Escape while it is up, so one press peels only this layer. -->
    <ConstituentDialog
      v-if="constituentOf"
      :code="constituentOf.code"
      :name="constituentOf.name"
      @close="constituentOf = null"
    />
  </section>
</template>
