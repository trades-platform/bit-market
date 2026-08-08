<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import { AxiosError } from "axios"
import {
  type Alert,
  type AlertTarget,
  alertFrequency,
  alertTargets,
  clearReadAlerts,
  deleteAlert,
  listAlerts,
  markAlertRead,
  markAllAlertsRead,
} from "../api/alerts"
import { type InstrumentType } from "../api/instruments"
import KlineModal from "../components/chart/KlineModal.vue"
import { ALL_INTERVALS } from "../components/chart/intervals"
import { formatLocalDateTime } from "../utils/datetime"
import { futuresMarket } from "../utils/futures"

const alerts = ref<Alert[]>([])
const loading = ref(false)
const error = ref("")
const unreadOnly = ref(false)
const busy = ref(false)

// Alerts expanded to their per-target breakdown. Collapsed by default: the feed
// is for triaging across alerts, and a 15-member scan expanded inline would push
// the next alert off screen.
const expanded = ref(new Set<number>())
// The target whose chart dialog is open, or null. The feed never renders a chart
// itself -- the overlay layers above it and closing returns to this same list.
const chartTarget = ref<AlertTarget | null>(null)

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

// Time-range filter (datetime-local values, i.e. the operator's local time).
// Defaults: from today 00:00 to the current moment.
const startLocal = ref(todayStart())
const endLocal = ref(toLocalInput(new Date()))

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

async function load(): Promise<void> {
  loading.value = true
  error.value = ""
  try {
    alerts.value = await listAlerts({
      unreadOnly: unreadOnly.value,
      start: toIso(startLocal.value),
      end: toIso(endLocal.value),
      limit: 200,
    })
  } catch (err) {
    error.value = describeError(err, "加载告警失败")
  } finally {
    loading.value = false
  }
}

function resetRange(): void {
  startLocal.value = todayStart()
  endLocal.value = toLocalInput(new Date())
  void load()
}

const unreadCount = computed(() => alerts.value.filter((a) => a.read_at === null).length)

function jobLabel(a: Alert): string {
  return a.job_display_name || a.job_name || (a.job_id != null ? `任务 #${a.job_id}` : "（未知任务）")
}

const BAND_LABELS: Record<string, string> = { upper: "上轨", lower: "下轨" }

// Reuses the chart's interval table so a timeframe reads the same everywhere
// ("1d" -> "日K") instead of this view inventing a second mapping.
const FREQ_LABELS: Record<string, string> = Object.fromEntries(
  ALL_INTERVALS.map((iv) => [iv.value, iv.label]),
)

function freqLabel(freq: string | undefined): string {
  if (!freq) return ""
  return FREQ_LABELS[freq] ?? freq
}

function formatValue(key: string, value: unknown): string {
  if (value === null || value === undefined) return "-"
  if (key === "band") return BAND_LABELS[String(value)] ?? String(value)
  if (typeof value === "number") {
    if (Number.isInteger(value)) return String(value)
    return value.toFixed(Math.abs(value) < 10 ? 4 : 2)
  }
  return String(value)
}

interface TargetField {
  key: string
  label: string
  /** Composes the cell from several payload keys; defaults to formatting `key`. */
  value?: (t: AlertTarget) => string
}

/**
 * Which payload keys to show per target, in order, per job.
 *
 * Job-specific because the keys are: rendering every key generically would
 * present settings (`period`, `std`) as findings. A job with no description here
 * falls back to listing whatever it recorded, so a new job's alerts stay
 * readable without touching this view.
 */
const TARGET_FIELDS: Record<string, TargetField[]> = {
  boll_band_touch: [
    // The timeframe rides along with the band: "上轨" says nothing about whether
    // it was reached on a 15-minute bar or a daily one, and that distinction is
    // the difference between noise and a signal.
    {
      key: "band",
      label: "轨道",
      value: (t) => `${freqLabel(t.frequency)} ${formatValue("band", t.band)}`.trim(),
    },
    { key: "percent_b", label: "%B" },
    { key: "price", label: "价格" },
    { key: "lower", label: "下轨" },
    { key: "mid", label: "中轨" },
    { key: "upper", label: "上轨" },
  ],
  below_ma_streak: [
    // Same idea: a run of bars means nothing without knowing how long a bar is.
    {
      key: "streak",
      label: "连续",
      value: (t) => `${formatValue("streak", t.streak)} 根${freqLabel(t.frequency)}`.trim(),
    },
    { key: "close", label: "收盘" },
    // The MA period belongs to the MA it describes, not to a column of its own.
    {
      key: "ma",
      label: "均线",
      value: (t) =>
        t.ma_period === undefined
          ? formatValue("ma", t.ma)
          : `MA${t.ma_period} ${formatValue("ma", t.ma)}`,
    },
  ],
}

// Shown elsewhere on the row, so never repeated inside a target's fields.
const HANDLED_KEYS = new Set([
  "code",
  "type",
  "name",
  "frequency",
  "job_name",
  "job_display_name",
])

/** The label/value pairs to show for one matched target. */
function targetFields(a: Alert, t: AlertTarget): { label: string; value: string }[] {
  const described = TARGET_FIELDS[a.job_name ?? ""]
  if (described) {
    return described
      .filter((f) => t[f.key] !== undefined)
      .map((f) => ({
        label: f.label,
        value: f.value ? f.value(t) : formatValue(f.key, t[f.key]),
      }))
  }
  // Unknown job: list what it did record rather than hiding the payload.
  return Object.entries(t)
    .filter(([k]) => !HANDLED_KEYS.has(k))
    .map(([k, v]) => ({ label: k, value: formatValue(k, v) }))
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
 * Futures must be pinned to their nanhua domain (the bare `futures` type is not
 * a valid market and the chart endpoint rejects it). Everything else -- including
 * a legacy target that records no type at all -- uses default routing, which an
 * empty string leaves to the endpoint.
 */
function marketFor(t: AlertTarget): string {
  return t.type === "futures" ? futuresMarket(t.code) : ""
}

function chartType(t: AlertTarget): InstrumentType | undefined {
  return t.type ? (t.type as InstrumentType) : undefined
}

/** A target as `code 名称`, or just the code when no name was recorded. */
function targetLabel(t: AlertTarget): string {
  return t.name ? `${t.code} ${t.name}` : t.code
}

/** One-line human summary of an alert payload. */
function summarize(a: Alert): string {
  const p = a.payload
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
  } catch (err) {
    error.value = describeError(err, "清除已读失败")
  } finally {
    busy.value = false
  }
}

async function onDelete(a: Alert): Promise<void> {
  try {
    await deleteAlert(a.id)
    alerts.value = alerts.value.filter((x) => x.id !== a.id)
  } catch (err) {
    error.value = describeError(err, "删除失败")
  }
}

function toggleUnreadOnly(): void {
  unreadOnly.value = !unreadOnly.value
  void load()
}

onMounted(() => {
  void load()
})
</script>

<template>
  <section class="space-y-4">
    <div class="flex flex-wrap items-end justify-between gap-3">
      <div class="flex flex-wrap items-end gap-3">
        <label class="flex flex-col text-xs font-medium text-gray-500">
          起始时间
          <input
            v-model="startLocal"
            type="datetime-local"
            class="mt-1 rounded-md border border-gray-300 bg-white px-2 py-1 text-sm"
          />
        </label>
        <label class="flex flex-col text-xs font-medium text-gray-500">
          结束时间
          <input
            v-model="endLocal"
            type="datetime-local"
            class="mt-1 rounded-md border border-gray-300 bg-white px-2 py-1 text-sm"
          />
        </label>
        <button
          type="button"
          class="rounded-md bg-blue-600 px-4 py-1.5 text-sm font-medium text-white hover:bg-blue-700"
          @click="load"
        >
          应用
        </button>
        <button
          v-if="startLocal || endLocal"
          type="button"
          class="rounded-md border border-gray-300 bg-white px-3 py-1.5 text-sm text-gray-700 hover:bg-gray-50"
          @click="resetRange"
        >
          重置为今日
        </button>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <span
          v-if="unreadCount > 0"
          class="mr-1 inline-flex items-center rounded-full bg-blue-600 px-2 py-0.5 text-xs font-medium text-white"
        >
          {{ unreadCount }} 未读
        </span>
        <button
          type="button"
          :class="[
            'rounded-md border px-3 py-1.5 text-sm transition-colors',
            unreadOnly
              ? 'border-blue-600 bg-blue-50 text-blue-700'
              : 'border-gray-300 text-gray-700 hover:bg-gray-50',
          ]"
          @click="toggleUnreadOnly"
        >
          只看未读
        </button>
        <button
          type="button"
          :disabled="busy || unreadCount === 0"
          class="rounded-md border border-gray-300 px-3 py-1.5 text-sm text-blue-700 hover:bg-blue-50 disabled:opacity-40"
          @click="onMarkAllRead"
        >
          全部标记已读
        </button>
        <button
          type="button"
          :disabled="busy"
          class="rounded-md border border-red-300 px-3 py-1.5 text-sm text-red-700 hover:bg-red-50 disabled:opacity-40"
          @click="onClearRead"
        >
          清除已读
        </button>
        <button
          type="button"
          class="rounded-md border border-gray-300 px-3 py-1.5 text-sm text-gray-700 hover:bg-gray-50"
          @click="load"
        >
          刷新
        </button>
      </div>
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
      <p class="text-sm text-gray-500">暂无告警记录</p>
      <p class="text-xs text-gray-400">定时任务命中并配置了 db 通知渠道时，会在此显示。</p>
    </div>

    <div v-else class="overflow-hidden rounded-lg border border-gray-200 shadow-sm">
      <table class="min-w-full divide-y divide-gray-200 text-sm">
        <thead class="bg-gray-50 text-left text-xs font-medium uppercase tracking-wide text-gray-500">
          <tr>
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
                'transition-colors hover:bg-gray-50',
                a.read_at === null ? 'bg-blue-50/40' : '',
              ]"
            >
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
              <td colspan="5" class="px-4 py-2">
                <ul class="divide-y divide-gray-200/70">
                  <li
                    v-for="t in targetsOf(a)"
                    :key="`${t.type ?? ''}:${t.code}`"
                    class="flex flex-wrap items-baseline gap-x-4 gap-y-1 py-1.5"
                  >
                    <button
                      type="button"
                      class="font-mono text-sm font-medium text-blue-700 hover:underline"
                      @click="chartTarget = t"
                    >
                      {{ t.code }}
                    </button>
                    <span v-if="t.name" class="text-sm text-gray-700">{{ t.name }}</span>
                    <span
                      v-for="f in targetFields(a, t)"
                      :key="f.label"
                      class="text-xs text-gray-600"
                    >
                      <span class="text-gray-400">{{ f.label }}</span>
                      <span class="ml-1 font-medium text-gray-800">{{ f.value }}</span>
                    </span>
                  </li>
                </ul>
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
      @close="chartTarget = null"
    />
  </section>
</template>
