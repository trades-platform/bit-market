<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import { AxiosError } from "axios"
import {
  type Alert,
  clearReadAlerts,
  deleteAlert,
  listAlerts,
  markAlertRead,
  markAllAlertsRead,
} from "../api/alerts"
import { formatLocalDateTime } from "../utils/datetime"

const alerts = ref<Alert[]>([])
const loading = ref(false)
const error = ref("")
const unreadOnly = ref(false)
const busy = ref(false)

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

interface Matched {
  code?: string
  streak?: number
}

/** One-line human summary of an alert payload. */
function summarize(a: Alert): string {
  const p = a.payload as Record<string, unknown>
  if (Array.isArray(p.matched)) {
    const matched = p.matched as Matched[]
    const codes = matched.map((m) => m.code).filter(Boolean).join("、")
    return `分组命中 ${p.matched_count ?? matched.length}/${p.scanned ?? "?"}：${codes}`
  }
  if (typeof p.code === "string") {
    const parts = [`${p.code}`]
    if (p.streak != null) parts.push(`连续 ${p.streak} 根`)
    if (p.close != null && p.ma != null) parts.push(`收 ${p.close} / MA ${p.ma}`)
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
          <tr
            v-for="a in alerts"
            :key="a.id"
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
              <div v-if="a.job_name" class="text-xs text-gray-400">{{ a.job_name }}</div>
            </td>
            <td class="px-4 py-2.5 text-gray-700">{{ summarize(a) }}</td>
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
        </tbody>
      </table>
    </div>
  </section>
</template>
