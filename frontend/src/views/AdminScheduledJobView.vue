<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue"
import { AxiosError } from "axios"
import {
  type JobRun,
  type ScheduledJob,
  type ScheduledJobCreate,
  type SchedulerMeta,
  type TriggerKind,
  createScheduledJob,
  deleteScheduledJob,
  disableScheduledJob,
  enableScheduledJob,
  getSchedulerMeta,
  listJobRuns,
  listScheduledJobs,
  updateScheduledJob,
} from "../api/scheduledJobs"

interface JobForm {
  name: string
  job_name: string
  code: string
  frequency: string
  trigger_kind: TriggerKind
  trigger_params: string
  params: string
  channels: string[]
  enabled: boolean
}

const FIXED_TIME_EXAMPLE = JSON.stringify({ time: "15:05", days: "weekdays" }, null, 2)
function windowedExample(frequency: string): string {
  return JSON.stringify(
    {
      sessions: [
        ["09:30", "11:30"],
        ["13:00", "15:00"],
      ],
      every: frequency,
      offset: "-5s",
      days: "weekdays",
    },
    null,
    2,
  )
}

function exampleTriggerParams(kind: TriggerKind, frequency: string): string {
  return kind === "windowed" ? windowedExample(frequency) : FIXED_TIME_EXAMPLE
}

function emptyForm(): JobForm {
  return {
    name: "",
    job_name: "",
    code: "",
    frequency: "5m",
    trigger_kind: "fixed_time",
    trigger_params: FIXED_TIME_EXAMPLE,
    params: "{}",
    channels: [],
    enabled: true,
  }
}

const meta = ref<SchedulerMeta | null>(null)
const jobs = ref<ScheduledJob[]>([])
const loading = ref(false)
const error = ref("")

// Periods not offered in the UI (windowed `every` can't step on these).
const HIDDEN_FREQUENCIES = new Set(["1d", "1w", "1M"])
const frequencyOptions = computed(() =>
  (meta.value?.frequencies ?? []).filter((f) => !HIDDEN_FREQUENCIES.has(f)),
)

// --- List search & filters ---
const search = ref("")
const statusFilter = ref<"all" | "enabled" | "disabled">("all")
const jobNameFilter = ref("")
const frequencyFilter = ref("")

const filteredJobs = computed(() => {
  const q = search.value.trim().toLowerCase()
  return jobs.value.filter((job) => {
    if (statusFilter.value === "enabled" && !job.enabled) return false
    if (statusFilter.value === "disabled" && job.enabled) return false
    if (jobNameFilter.value && job.job_name !== jobNameFilter.value) return false
    if (frequencyFilter.value && job.frequency !== frequencyFilter.value) return false
    if (q) {
      const hay = `${job.name} ${job.code ?? ""} ${job.job_name} ${job.frequency}`.toLowerCase()
      if (!hay.includes(q)) return false
    }
    return true
  })
})

function resetFilters(): void {
  search.value = ""
  statusFilter.value = "all"
  jobNameFilter.value = ""
  frequencyFilter.value = ""
}

const createForm = reactive<JobForm>(emptyForm())
const creating = ref(false)

const editingId = ref<number | null>(null)
const editForm = reactive<JobForm>(emptyForm())
const savingEdit = ref(false)

const runsByJob = reactive<Record<number, JobRun[]>>({})
const expandedJob = ref<number | null>(null)

function describeError(err: unknown, fallback: string): string {
  if (err instanceof AxiosError) {
    const detail = err.response?.data?.detail
    if (typeof detail === "string") return detail
    if (Array.isArray(detail) && detail.length > 0) {
      const messages = detail
        .map((item) => {
          const loc = Array.isArray(item?.loc) ? item.loc[item.loc.length - 1] : undefined
          const msg = typeof item?.msg === "string" ? item.msg : ""
          return loc ? `${loc}: ${msg}` : msg
        })
        .filter(Boolean)
      if (messages.length > 0) return messages.join("；")
    }
  }
  return fallback
}

function parseJsonField(label: string, raw: string): Record<string, unknown> {
  const trimmed = raw.trim()
  if (!trimmed) return {}
  let parsed: unknown
  try {
    parsed = JSON.parse(trimmed)
  } catch {
    throw new Error(`${label} 不是合法的 JSON`)
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    throw new Error(`${label} 必须是 JSON 对象`)
  }
  return parsed as Record<string, unknown>
}

function buildPayload(form: JobForm): ScheduledJobCreate {
  return {
    name: form.name.trim(),
    job_name: form.job_name,
    code: form.code.trim(),
    frequency: form.frequency,
    trigger_kind: form.trigger_kind,
    trigger_params: parseJsonField("触发参数", form.trigger_params),
    params: parseJsonField("任务参数", form.params),
    channels: [...form.channels],
    enabled: form.enabled,
  }
}

async function load(): Promise<void> {
  loading.value = true
  error.value = ""
  try {
    const [m, list] = await Promise.all([getSchedulerMeta(), listScheduledJobs()])
    meta.value = m
    jobs.value = list
    if (!createForm.job_name && m.job_names.length > 0) {
      createForm.job_name = m.job_names[0].name
    }
  } catch (err) {
    error.value = describeError(err, "加载任务列表失败")
  } finally {
    loading.value = false
  }
}

function onCreateTriggerKindChange(): void {
  createForm.trigger_params = exampleTriggerParams(createForm.trigger_kind, createForm.frequency)
}

/** Keep a windowed spec's `every` in sync with the chosen K-line period. */
function syncEveryToFrequency(form: JobForm): void {
  if (form.trigger_kind !== "windowed") return
  let parsed: unknown
  try {
    parsed = JSON.parse(form.trigger_params)
  } catch {
    return // leave manually-edited / invalid JSON untouched
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return
  ;(parsed as Record<string, unknown>).every = form.frequency
  form.trigger_params = JSON.stringify(parsed, null, 2)
}

function onCreateFrequencyChange(): void {
  syncEveryToFrequency(createForm)
}

function onEditFrequencyChange(): void {
  syncEveryToFrequency(editForm)
}

function toggleChannel(form: JobForm, channel: string): void {
  const idx = form.channels.indexOf(channel)
  if (idx === -1) form.channels.push(channel)
  else form.channels.splice(idx, 1)
}

async function submitCreate(): Promise<void> {
  error.value = ""
  let payload: ScheduledJobCreate
  try {
    payload = buildPayload(createForm)
  } catch (err) {
    error.value = err instanceof Error ? err.message : "表单校验失败"
    return
  }
  if (!payload.name || !payload.job_name) {
    error.value = "请填写任务名称并选择任务类型"
    return
  }
  if (!payload.code) {
    error.value = "请填写标的代码"
    return
  }
  creating.value = true
  try {
    await createScheduledJob(payload)
    Object.assign(createForm, emptyForm())
    if (meta.value && meta.value.job_names.length > 0) {
      createForm.job_name = meta.value.job_names[0].name
    }
    await load()
  } catch (err) {
    error.value = describeError(err, "创建任务失败")
  } finally {
    creating.value = false
  }
}

function startEdit(job: ScheduledJob): void {
  editingId.value = job.id
  Object.assign(editForm, {
    name: job.name,
    job_name: job.job_name,
    code: job.code ?? "",
    frequency: job.frequency,
    trigger_kind: job.trigger_kind,
    trigger_params: JSON.stringify(job.trigger_params, null, 2),
    params: JSON.stringify(job.params, null, 2),
    channels: [...job.channels],
    enabled: job.enabled,
  })
}

function cancelEdit(): void {
  editingId.value = null
}

async function submitEdit(): Promise<void> {
  if (editingId.value === null) return
  error.value = ""
  let payload: ScheduledJobCreate
  try {
    payload = buildPayload(editForm)
  } catch (err) {
    error.value = err instanceof Error ? err.message : "表单校验失败"
    return
  }
  if (!payload.code) {
    error.value = "请填写标的代码"
    return
  }
  savingEdit.value = true
  try {
    await updateScheduledJob(editingId.value, payload)
    editingId.value = null
    await load()
  } catch (err) {
    error.value = describeError(err, "保存任务失败")
  } finally {
    savingEdit.value = false
  }
}

async function toggleEnabled(job: ScheduledJob): Promise<void> {
  error.value = ""
  try {
    if (job.enabled) await disableScheduledJob(job.id)
    else await enableScheduledJob(job.id)
    await load()
  } catch (err) {
    error.value = describeError(err, "切换状态失败")
  }
}

async function remove(job: ScheduledJob): Promise<void> {
  if (!window.confirm(`删除任务 “${job.name}”？`)) return
  error.value = ""
  try {
    await deleteScheduledJob(job.id)
    await load()
  } catch (err) {
    error.value = describeError(err, "删除任务失败")
  }
}

async function toggleRuns(job: ScheduledJob): Promise<void> {
  if (expandedJob.value === job.id) {
    expandedJob.value = null
    return
  }
  expandedJob.value = job.id
  try {
    runsByJob[job.id] = await listJobRuns(job.id, 10)
  } catch (err) {
    error.value = describeError(err, "加载运行记录失败")
  }
}

function formatTime(value: string | null): string {
  if (!value) return "—"
  return new Date(value).toLocaleString()
}

onMounted(() => {
  void load()
})
</script>

<template>
  <div>
    <header class="mb-4">
      <h2 class="text-lg font-semibold text-gray-900">定时任务</h2>
      <p class="mt-1 text-sm text-gray-500">
        管理后台定时/间隔执行的监控任务。任务在独立的调度进程中运行，编辑后约 1 分钟内生效。
      </p>
    </header>

    <p v-if="error" class="mb-4 rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>

    <!-- Create form -->
    <section class="mb-8 rounded-lg border border-gray-200 p-4">
      <h3 class="mb-3 text-sm font-medium text-gray-900">新建任务</h3>
      <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
        <label class="block text-sm">
          <span class="text-gray-700">任务名称</span>
          <input
            v-model="createForm.name"
            type="text"
            placeholder="例如：沪深300 跌破 MA20 监控"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
          />
        </label>
        <label class="block text-sm">
          <span class="text-gray-700">任务类型</span>
          <select
            v-model="createForm.job_name"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
          >
            <option v-for="j in meta?.job_names ?? []" :key="j.name" :value="j.name">
              {{ j.name }}{{ j.description ? ` — ${j.description}` : "" }}
            </option>
          </select>
        </label>
        <label class="block text-sm">
          <span class="text-gray-700">标的代码</span>
          <input
            v-model="createForm.code"
            type="text"
            placeholder="例如：000300"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
          />
        </label>
        <label class="block text-sm">
          <span class="text-gray-700">K线周期</span>
          <select
            v-model="createForm.frequency"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
            @change="onCreateFrequencyChange"
          >
            <option v-for="f in frequencyOptions" :key="f" :value="f">{{ f }}</option>
          </select>
        </label>
        <label class="block text-sm">
          <span class="text-gray-700">触发方式</span>
          <select
            v-model="createForm.trigger_kind"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
            @change="onCreateTriggerKindChange"
          >
            <option v-for="k in meta?.trigger_kinds ?? []" :key="k" :value="k">{{ k }}</option>
          </select>
        </label>
        <div class="block text-sm">
          <span class="text-gray-700">通知渠道</span>
          <div class="mt-1 flex flex-wrap gap-3">
            <label
              v-for="c in meta?.channels ?? []"
              :key="c"
              class="flex items-center gap-1 text-sm text-gray-700"
            >
              <input
                type="checkbox"
                :checked="createForm.channels.includes(c)"
                @change="toggleChannel(createForm, c)"
              />
              {{ c }}
            </label>
          </div>
        </div>
        <label class="block text-sm md:col-span-1">
          <span class="text-gray-700">触发参数 (JSON)</span>
          <textarea
            v-model="createForm.trigger_params"
            rows="6"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 font-mono text-xs"
          ></textarea>
        </label>
        <label class="block text-sm md:col-span-1">
          <span class="text-gray-700">任务参数 (JSON)</span>
          <textarea
            v-model="createForm.params"
            rows="6"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 font-mono text-xs"
          ></textarea>
        </label>
      </div>
      <div class="mt-4 flex items-center gap-3">
        <label class="flex items-center gap-1 text-sm text-gray-700">
          <input v-model="createForm.enabled" type="checkbox" /> 启用
        </label>
        <button
          type="button"
          :disabled="creating"
          class="rounded bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
          @click="submitCreate"
        >
          {{ creating ? "创建中…" : "创建任务" }}
        </button>
      </div>
    </section>

    <!-- Job list -->
    <section>
      <div class="mb-4 flex flex-wrap items-center gap-2">
        <input
          v-model="search"
          type="search"
          placeholder="搜索名称 / 代码 / 类型…"
          class="w-56 rounded border border-gray-300 px-3 py-2 text-sm"
        />
        <select
          v-model="statusFilter"
          class="rounded border border-gray-300 px-3 py-2 text-sm"
        >
          <option value="all">全部状态</option>
          <option value="enabled">启用</option>
          <option value="disabled">停用</option>
        </select>
        <select
          v-model="jobNameFilter"
          class="rounded border border-gray-300 px-3 py-2 text-sm"
        >
          <option value="">全部类型</option>
          <option v-for="j in meta?.job_names ?? []" :key="j.name" :value="j.name">{{ j.name }}</option>
        </select>
        <select
          v-model="frequencyFilter"
          class="rounded border border-gray-300 px-3 py-2 text-sm"
        >
          <option value="">全部周期</option>
          <option v-for="f in frequencyOptions" :key="f" :value="f">{{ f }}</option>
        </select>
        <button
          type="button"
          class="rounded border border-gray-300 px-3 py-2 text-sm text-gray-700"
          @click="resetFilters"
        >
          重置
        </button>
        <span class="ml-auto text-xs text-gray-400">共 {{ filteredJobs.length }} / {{ jobs.length }} 条</span>
      </div>
      <p v-if="loading" class="text-sm text-gray-500">加载中…</p>
      <p v-else-if="jobs.length === 0" class="text-sm text-gray-500">暂无任务。</p>
      <p v-else-if="filteredJobs.length === 0" class="text-sm text-gray-500">没有匹配的任务。</p>
      <ul v-else class="space-y-3">
        <li v-for="job in filteredJobs" :key="job.id" class="rounded-lg border border-gray-200 p-4">
          <div class="flex flex-wrap items-start justify-between gap-3">
            <div>
              <div class="flex items-center gap-2">
                <span class="font-medium text-gray-900">{{ job.name }}</span>
                <span
                  class="rounded px-2 py-0.5 text-xs"
                  :class="job.enabled ? 'bg-green-100 text-green-700' : 'bg-gray-100 text-gray-500'"
                >
                  {{ job.enabled ? "启用" : "停用" }}
                </span>
              </div>
              <div class="mt-1 text-xs text-gray-500">
                {{ job.job_name }} · {{ job.code ?? "批量" }} · {{ job.frequency }} ·
                {{ job.trigger_kind }} · 渠道：{{ job.channels.join(", ") || "无" }}
              </div>
              <div class="mt-1 text-xs text-gray-400">上次运行：{{ formatTime(job.last_run_at) }}</div>
            </div>
            <div class="flex flex-wrap gap-2">
              <button
                type="button"
                class="rounded border border-gray-300 px-3 py-1 text-xs text-gray-700"
                @click="toggleRuns(job)"
              >
                运行记录
              </button>
              <button
                type="button"
                class="rounded border border-gray-300 px-3 py-1 text-xs text-gray-700"
                @click="toggleEnabled(job)"
              >
                {{ job.enabled ? "停用" : "启用" }}
              </button>
              <button
                type="button"
                class="rounded border border-gray-300 px-3 py-1 text-xs text-gray-700"
                @click="startEdit(job)"
              >
                编辑
              </button>
              <button
                type="button"
                class="rounded border border-red-300 px-3 py-1 text-xs text-red-600"
                @click="remove(job)"
              >
                删除
              </button>
            </div>
          </div>

          <!-- Runs -->
          <div v-if="expandedJob === job.id" class="mt-3 border-t border-gray-100 pt-3">
            <p v-if="!runsByJob[job.id] || runsByJob[job.id].length === 0" class="text-xs text-gray-500">
              暂无运行记录。
            </p>
            <table v-else class="w-full text-left text-xs">
              <thead class="text-gray-500">
                <tr>
                  <th class="py-1 pr-3">开始</th>
                  <th class="py-1 pr-3">状态</th>
                  <th class="py-1 pr-3">耗时</th>
                  <th class="py-1">错误</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="run in runsByJob[job.id]" :key="run.id" class="border-t border-gray-50">
                  <td class="py-1 pr-3">{{ formatTime(run.started_at) }}</td>
                  <td class="py-1 pr-3">{{ run.status }}</td>
                  <td class="py-1 pr-3">{{ run.duration_ms ?? "—" }} ms</td>
                  <td class="py-1 text-red-600">{{ run.error ?? "" }}</td>
                </tr>
              </tbody>
            </table>
          </div>

          <!-- Edit form -->
          <div v-if="editingId === job.id" class="mt-4 border-t border-gray-100 pt-4">
            <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
              <label class="block text-sm">
                <span class="text-gray-700">任务名称</span>
                <input
                  v-model="editForm.name"
                  type="text"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
                />
              </label>
              <label class="block text-sm">
                <span class="text-gray-700">任务类型</span>
                <select
                  v-model="editForm.job_name"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
                >
                  <option v-for="j in meta?.job_names ?? []" :key="j.name" :value="j.name">
                    {{ j.name }}
                  </option>
                </select>
              </label>
              <label class="block text-sm">
                <span class="text-gray-700">标的代码</span>
                <input
                  v-model="editForm.code"
                  type="text"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
                />
              </label>
              <label class="block text-sm">
                <span class="text-gray-700">K线周期</span>
                <select
                  v-model="editForm.frequency"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
                  @change="onEditFrequencyChange"
                >
                  <option v-for="f in frequencyOptions" :key="f" :value="f">{{ f }}</option>
                </select>
              </label>
              <label class="block text-sm">
                <span class="text-gray-700">触发方式</span>
                <select
                  v-model="editForm.trigger_kind"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
                >
                  <option v-for="k in meta?.trigger_kinds ?? []" :key="k" :value="k">{{ k }}</option>
                </select>
              </label>
              <div class="block text-sm">
                <span class="text-gray-700">通知渠道</span>
                <div class="mt-1 flex flex-wrap gap-3">
                  <label
                    v-for="c in meta?.channels ?? []"
                    :key="c"
                    class="flex items-center gap-1 text-sm text-gray-700"
                  >
                    <input
                      type="checkbox"
                      :checked="editForm.channels.includes(c)"
                      @change="toggleChannel(editForm, c)"
                    />
                    {{ c }}
                  </label>
                </div>
              </div>
              <label class="block text-sm">
                <span class="text-gray-700">触发参数 (JSON)</span>
                <textarea
                  v-model="editForm.trigger_params"
                  rows="6"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 font-mono text-xs"
                ></textarea>
              </label>
              <label class="block text-sm">
                <span class="text-gray-700">任务参数 (JSON)</span>
                <textarea
                  v-model="editForm.params"
                  rows="6"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 font-mono text-xs"
                ></textarea>
              </label>
            </div>
            <div class="mt-3 flex items-center gap-3">
              <label class="flex items-center gap-1 text-sm text-gray-700">
                <input v-model="editForm.enabled" type="checkbox" /> 启用
              </label>
              <button
                type="button"
                :disabled="savingEdit"
                class="rounded bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
                @click="submitEdit"
              >
                {{ savingEdit ? "保存中…" : "保存" }}
              </button>
              <button
                type="button"
                class="rounded border border-gray-300 px-4 py-2 text-sm text-gray-700"
                @click="cancelEdit"
              >
                取消
              </button>
            </div>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>
