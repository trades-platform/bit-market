<script setup lang="ts">
import { AxiosError } from "axios"
import { computed, onMounted, reactive, ref } from "vue"
import {
  type AgentLimitsOut,
  type AgentPresetFull,
  type AnthropicProvider,
  type SeatPin,
  createAgentPreset,
  deleteAgentPreset,
  listAgentPresets,
  setAgentPresetEnabled,
  setDefaultAgentPreset,
  updateAgentPreset,
  validateAgentPreset,
} from "../../api/trendAgents"
import {
  DEFAULT_ROLE_LABELS,
  type EditState,
  type PresetForm,
  type SeatForm,
  SOURCE_LABELS,
  defaultLines,
  emptyPresetForm,
  emptySeat,
  formToBody,
  pinText,
  presetFormProblems,
  presetStatusLabel,
  presetStatusTone,
  presetToForm,
  problemTexts,
  restrictedHint,
  rowActions,
  runLocked,
  seatKey,
  seatSnapshot,
  unavailableProviderOption,
} from "../../utils/trendAgentPresets"

// Agent 预设 (admins only; the parent shows this tab when GET /agents says `admin: true`).
// Web presets are editable here; config (.env) presets and the limits are shown read-only.
// Saving is two steps: 校验 (/agents/validate returns each claude seat's snapshot + token), then
// 确认保存 sends the tokens; any edit after 校验 asks for a new one.

const emit = defineEmits<{ changed: [] }>()

const presets = ref<AgentPresetFull[]>([])
const limits = ref<AgentLimitsOut | null>(null)
const providers = ref<AnthropicProvider[]>([])
const defaultAgentId = ref<string | null>(null)
const jobDefaultAgentId = ref<string | null>(null)
const loading = ref(false)
const error = ref("")
const notice = ref("")

const edit = ref<EditState | null>(null)
const form = reactive<PresetForm>(emptyPresetForm())
const serverProblems = ref<string[]>([])
/** A write in flight (save or a row action): every other write is disabled meanwhile. */
const busy = ref(false)
/** A write was sent and no list read has succeeded since: the shown rows may be outdated. */
const stale = ref(false)
/** The confirmed snapshot: tokens plus the body they were issued for. */
const confirmed = ref<{ pins: SeatPin[]; body: string } | null>(null)
let loadSeq = 0

const creating = computed(() => edit.value?.mode === "create")
const readOnly = computed(() => edit.value?.mode === "view")
const editingId = computed(() => (edit.value && edit.value.mode !== "create" ? edit.value.id : ""))
const clientProblems = computed(() =>
  edit.value === null || readOnly.value
    ? []
    : presetFormProblems(form, limits.value, providers.value, creating.value),
)
const hint = computed(() => restrictedHint(form))
const bodyNow = computed(() => JSON.stringify(formToBody(form)))
const pins = computed(() => (confirmed.value && confirmed.value.body === bodyNow.value ? confirmed.value.pins : null))
/** Row writes wait for the form, a write in flight and any list load (rows must be the server's). */
const rowsLocked = computed(() => edit.value !== null || busy.value || loading.value || stale.value)
const defaults = computed(() => defaultLines(defaultAgentId.value, jobDefaultAgentId.value))

function describeError(err: unknown, fallback: string): string {
  if (err instanceof AxiosError) {
    const detail = err.response?.data?.detail
    if (typeof detail === "string") return detail
  }
  return fallback
}

function jobList(p: AgentPresetFull): string {
  return (Array.isArray(p.jobs) ? p.jobs : []).map((j) => `#${j.id} ${j.name}`).join("、")
}

async function load(): Promise<void> {
  const seq = ++loadSeq
  loading.value = true
  try {
    const data = await listAgentPresets()
    if (seq !== loadSeq) return
    error.value = ""
    stale.value = false
    if (!data.admin) {
      presets.value = []
      return
    }
    presets.value = data.presets
    limits.value = data.limits
    providers.value = data.providers
    defaultAgentId.value = data.default_agent_id
    jobDefaultAgentId.value = data.job_default_agent_id
  } catch (err) {
    if (seq === loadSeq) error.value = describeError(err, "加载 agent 预设失败")
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

function open(next: EditState, values: PresetForm): void {
  edit.value = next
  Object.assign(form, values)
  serverProblems.value = []
  confirmed.value = null
}

function startCreate(): void {
  if (rowsLocked.value) return
  open({ mode: "create" }, emptyPresetForm())
}

function startEdit(p: AgentPresetFull): void {
  if (rowsLocked.value) return
  open(p.source === "config" ? { mode: "view", id: p.id } : { mode: "edit", id: p.id }, presetToForm(p))
}

function closeForm(): void {
  if (busy.value) return
  edit.value = null
  serverProblems.value = []
  confirmed.value = null
}

function addRole(): void {
  form.roles.push({ name: "", label: "", focus: "", seat: emptySeat() })
}

function removeRole(index: number): void {
  form.roles.splice(index, 1)
}

function setKind(seat: SeatForm, kind: string): void {
  seat.kind = kind === "copilot" ? "copilot" : "claude"
  seat.providerId = ""
  seat.model = ""
}

async function check(): Promise<void> {
  const target = edit.value
  if (!target || target.mode === "view" || busy.value || clientProblems.value.length > 0) return
  busy.value = true
  serverProblems.value = []
  error.value = ""
  notice.value = ""
  const body = formToBody(form)
  const sent = JSON.stringify(body)
  try {
    const result = await validateAgentPreset(target.mode === "create" ? "create" : "update", body)
    if (edit.value !== target) return
    if (!result.ok) {
      serverProblems.value = problemTexts(result.problems)
      confirmed.value = null
      return
    }
    confirmed.value = { pins: result.pins, body: sent }
  } catch (err) {
    error.value = describeError(err, "校验失败")
  } finally {
    busy.value = false
  }
}

async function save(): Promise<void> {
  const target = edit.value
  const confirmedPins = pins.value
  if (!target || target.mode === "view" || busy.value || confirmedPins === null) return
  error.value = ""
  notice.value = ""
  const body = formToBody(form, confirmedPins)
  // The lock stays held until the list is reloaded, so no write starts from stale rows.
  await runLocked(
    busy,
    async () => {
      try {
        if (target.mode === "create") await createAgentPreset(body)
        else await updateAgentPreset(target.id, body)
        notice.value = `已保存预设 ${body.id}`
        edit.value = null
        confirmed.value = null
        serverProblems.value = []
        emit("changed")
      } catch (err) {
        confirmed.value = null
        error.value = describeError(err, "保存失败")
      }
    },
    load,
    stale,
  )
}

async function act(fn: () => Promise<unknown>, done: string, fallback: string): Promise<void> {
  if (rowsLocked.value) return
  error.value = ""
  notice.value = ""
  await runLocked(
    busy,
    async () => {
      try {
        await fn()
        notice.value = done
        emit("changed")
      } catch (err) {
        error.value = describeError(err, fallback)
      }
    },
    load,
    stale,
  )
}

function toggleDefault(p: AgentPresetFull): void {
  void act(
    () => setDefaultAgentPreset(p.id, !p.is_default),
    p.is_default ? `已取消默认：${p.id}` : `已设为默认：${p.id}`,
    "设置默认失败",
  )
}

function toggleEnabled(p: AgentPresetFull): void {
  if (p.enabled && jobList(p)) {
    error.value = `预设被定时任务引用，不能停用：${jobList(p)}；请先修改这些任务的 agent_id`
    return
  }
  void act(() => setAgentPresetEnabled(p.id, !p.enabled), `${p.enabled ? "已停用" : "已启用"}：${p.id}`, "操作失败")
}

function remove(p: AgentPresetFull): void {
  if (!p.conflict && jobList(p)) {
    error.value = `预设被定时任务引用，不能删除：${jobList(p)}；请先修改这些任务的 agent_id`
    return
  }
  const extra = p.is_default ? "（它是默认预设，删除后回到自动选择）" : ""
  if (!window.confirm(`删除 agent 预设 ${p.id}${extra}？`)) return
  void act(() => deleteAgentPreset(p.id), `已删除：${p.id}`, "删除失败")
}

function providerOption(p: AnthropicProvider): string {
  return p.problem ? `${p.name}（${p.problem}）` : `${p.name} · ${p.model ?? "—"}`
}

function willPin(seat: SeatForm, key: string): string {
  if (pins.value) return pinText(pins.value, key) || "—"
  const preview = seatSnapshot(seat, providers.value)
  return preview ? `${preview}（待校验确认）` : "（校验后显示）"
}

function when(iso: string | null): string {
  return iso ? iso.replace("T", " ").slice(0, 16) : "—"
}

onMounted(load)
</script>

<template>
  <div>
    <p class="mb-3 text-sm text-gray-500">
      网页预设保存在数据库，网页与调度器在每次请求/运行时读取最新配置。配置文件（.env 的 TREND_AGENT_PRESETS）
      中的预设只读、同 id 时优先；总开关与各项上限（TREND_AGENT_LIMITS）只能在 .env 修改。claude 座位保存时固定所选
      provider 的地址与模型，之后 provider 被修改则该预设拒绝启动，需重新保存。
    </p>

    <p v-if="error" class="mb-3 rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>
    <p v-if="notice" class="mb-3 rounded bg-green-50 px-3 py-2 text-sm text-green-700">{{ notice }}</p>
    <p v-if="stale && !loading" class="mb-3 rounded bg-amber-50 px-3 py-2 text-sm text-amber-800">
      写入后未能重新读取预设列表，列表可能已过期，写操作已暂停；请点击“刷新”重试。
    </p>

    <section v-if="limits" class="mb-4 rounded-md border border-gray-200 bg-gray-50 p-3 text-sm text-gray-700">
      <h3 class="mb-1 font-medium text-gray-900">上限（只读，来自 .env）</h3>
      <p>
        总开关：{{ limits.enabled ? "开启" : "关闭" }} · 成员 ≤ {{ limits.max_roles }} · 轮数 ≤ {{ limits.max_rounds }} ·
        单轮 ≤ {{ limits.max_turn_timeout }}s · 总计 ≤ {{ limits.max_total_timeout }}s · 摘要 ≤
        {{ limits.max_summary_timeout }}s · 启动 ≤ {{ limits.max_start_timeout }}s · 并发 {{ limits.max_concurrent }} ·
        每次任务讨论 ≤ {{ limits.max_job_discussions }} · 允许类型 {{ limits.allowed_kinds.join("/") }}
      </p>
      <p v-for="(line, i) in defaults" :key="i" class="mt-1">{{ line }}</p>
    </section>

    <div class="mb-3 flex gap-2">
      <button
        type="button"
        class="rounded bg-blue-600 px-3 py-1.5 text-sm text-white hover:bg-blue-700 disabled:opacity-50"
        :disabled="rowsLocked"
        @click="startCreate"
      >
        新建预设
      </button>
      <button type="button" class="rounded border px-3 py-1.5 text-sm text-gray-700" :disabled="loading" @click="load">
        刷新
      </button>
    </div>

    <div class="overflow-x-auto rounded-md border border-gray-200 bg-white">
      <table class="min-w-full text-sm">
        <thead class="bg-gray-50 text-left text-gray-600">
          <tr>
            <th class="px-3 py-2">id</th>
            <th class="px-3 py-2">名称</th>
            <th class="px-3 py-2">来源</th>
            <th class="px-3 py-2">启用</th>
            <th class="px-3 py-2">受限</th>
            <th class="px-3 py-2">默认</th>
            <th class="px-3 py-2">成员</th>
            <th class="px-3 py-2">状态</th>
            <th class="px-3 py-2">更新</th>
            <th class="px-3 py-2">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="p in presets" :key="`${p.source}-${p.id}`" class="border-t border-gray-100 align-top">
            <td class="px-3 py-2 font-mono">{{ p.id }}</td>
            <td class="px-3 py-2">{{ p.label }}</td>
            <td class="px-3 py-2">
              {{ SOURCE_LABELS[p.source] ?? p.source }}
              <span v-if="p.conflict" class="ml-1 rounded bg-amber-50 px-1 text-xs text-amber-800">与 .env 冲突</span>
            </td>
            <td class="px-3 py-2">{{ p.enabled ? "是" : "否" }}</td>
            <td class="px-3 py-2">{{ p.restricted ? "受限" : "开放" }}</td>
            <td class="px-3 py-2">{{ p.is_default ? "默认" : "" }}</td>
            <td class="px-3 py-2">{{ p.members ?? "—" }}</td>
            <td class="px-3 py-2">
              <span class="rounded px-1.5 py-0.5 text-xs" :class="presetStatusTone(p.status)">
                {{ presetStatusLabel(p.status) }}
              </span>
              <ul v-if="problemTexts(p.problems).length" class="mt-1 list-disc pl-4 text-xs text-gray-600">
                <li v-for="(problem, i) in problemTexts(p.problems)" :key="i">{{ problem }}</li>
              </ul>
              <p v-if="jobList(p)" class="mt-1 text-xs text-gray-500">被任务引用：{{ jobList(p) }}</p>
            </td>
            <td class="px-3 py-2 text-xs text-gray-500">
              {{ when(p.updated_at) }}<template v-if="p.updated_by"> · {{ p.updated_by }}</template>
            </td>
            <td class="whitespace-nowrap px-3 py-2">
              <button
                v-if="rowActions(p).edit"
                type="button"
                class="mr-2 text-blue-700 hover:underline disabled:opacity-50"
                :disabled="rowsLocked"
                @click="startEdit(p)"
              >
                {{ p.status === "provider_changed" ? "重新保存" : "编辑" }}
              </button>
              <button
                v-if="rowActions(p).view"
                type="button"
                class="mr-2 text-blue-700 hover:underline disabled:opacity-50"
                :disabled="rowsLocked"
                @click="startEdit(p)"
              >
                查看
              </button>
              <button
                v-if="rowActions(p).toggleDefault"
                type="button"
                class="mr-2 text-blue-700 hover:underline disabled:opacity-50"
                :disabled="rowsLocked"
                @click="toggleDefault(p)"
              >
                {{ p.is_default ? "取消默认" : "设为默认" }}
              </button>
              <button
                v-if="rowActions(p).toggleEnabled"
                type="button"
                class="mr-2 text-blue-700 hover:underline disabled:opacity-50"
                :disabled="rowsLocked"
                @click="toggleEnabled(p)"
              >
                {{ p.enabled ? "停用" : "启用" }}
              </button>
              <button
                v-if="rowActions(p).remove"
                type="button"
                class="text-red-700 hover:underline disabled:opacity-50"
                :disabled="rowsLocked"
                @click="remove(p)"
              >
                删除
              </button>
              <span v-if="p.source !== 'db'" class="text-xs text-gray-500">只读（.env）</span>
              <span v-else-if="p.conflict" class="text-xs text-gray-500">被 .env 同名预设覆盖，仅可删除</span>
            </td>
          </tr>
          <tr v-if="presets.length === 0 && !loading">
            <td colspan="10" class="px-3 py-4 text-center text-gray-500">尚无 agent 预设</td>
          </tr>
        </tbody>
      </table>
    </div>

    <form v-if="edit !== null" class="mt-4 rounded-md border border-gray-200 bg-white p-4" @submit.prevent="check">
      <h3 class="mb-3 font-medium text-gray-900">
        {{ creating ? "新建 agent 预设" : readOnly ? `查看预设 ${editingId}（只读，请在 .env 修改）` : `编辑预设 ${editingId}` }}
      </h3>
      <fieldset :disabled="readOnly || busy" class="space-y-4">
        <div class="grid grid-cols-1 gap-3 sm:grid-cols-4">
          <label class="block">
            <span class="text-sm text-gray-600">id</span>
            <input v-model="form.id" :disabled="!creating" class="mt-1 w-full rounded border px-2 py-1 font-mono" />
          </label>
          <label class="block">
            <span class="text-sm text-gray-600">名称</span>
            <input v-model="form.label" class="mt-1 w-full rounded border px-2 py-1" />
          </label>
          <label class="flex items-center gap-2 pt-6 text-sm">
            <input v-model="form.enabled" type="checkbox" /> 启用
          </label>
          <label class="block">
            <span class="text-sm text-gray-600">受限</span>
            <select v-model="form.restricted" class="mt-1 w-full rounded border px-2 py-1">
              <option value="auto">自动（成员 ≥ 2 受限）</option>
              <option value="yes">受限（仅 agent 管理员）</option>
              <option value="no">开放（所有可写用户）</option>
            </select>
          </label>
        </div>
        <p v-if="hint" class="rounded bg-amber-50 px-2 py-1 text-sm text-amber-800">{{ hint }}</p>

        <div class="rounded border border-gray-100 p-3">
          <h4 class="mb-2 text-sm font-medium text-gray-800">协调者</h4>
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <label class="block">
              <span class="text-sm text-gray-600">类型</span>
              <select
                :value="form.coordinator.kind"
                class="mt-1 w-full rounded border px-2 py-1"
                @change="setKind(form.coordinator, ($event.target as HTMLSelectElement).value)"
              >
                <option value="claude">claude</option>
                <option value="copilot">copilot</option>
              </select>
            </label>
            <label v-if="form.coordinator.kind === 'claude'" class="block sm:col-span-2">
              <span class="text-sm text-gray-600">provider（anthropic 协议）</span>
              <select v-model="form.coordinator.providerId" class="mt-1 w-full rounded border px-2 py-1">
                <option value="">请选择</option>
                <option
                  v-if="unavailableProviderOption(form.coordinator, providers)"
                  :value="form.coordinator.providerId"
                  disabled
                >
                  {{ unavailableProviderOption(form.coordinator, providers) }}
                </option>
                <option v-for="p in providers" :key="p.id" :value="p.id" :disabled="!!p.problem">
                  {{ providerOption(p) }}
                </option>
              </select>
              <span v-if="!creating" class="mt-1 block text-xs text-gray-500">
                当前已固定：{{ form.coordinator.pinned || "—" }}
              </span>
              <span v-if="!readOnly" class="mt-1 block text-xs text-gray-700">
                本次将固定：{{ willPin(form.coordinator, seatKey(null)) }}
              </span>
            </label>
            <label v-else class="block sm:col-span-2">
              <span class="text-sm text-gray-600">model（可选）</span>
              <input v-model="form.coordinator.model" class="mt-1 w-full rounded border px-2 py-1" />
            </label>
          </div>
        </div>

        <div class="rounded border border-gray-100 p-3">
          <div class="mb-2 flex items-center justify-between">
            <h4 class="text-sm font-medium text-gray-800">
              成员（{{ form.roles.length }}<template v-if="limits"> / 上限 {{ limits.max_roles }}</template>）
            </h4>
            <button type="button" class="text-sm text-blue-700 hover:underline" @click="addRole">添加成员</button>
          </div>
          <div v-for="(role, i) in form.roles" :key="i" class="mb-3 rounded bg-gray-50 p-2">
            <div class="grid grid-cols-1 gap-2 sm:grid-cols-4">
              <label class="block">
                <span class="text-xs text-gray-600">角色名</span>
                <input v-model="role.name" class="mt-1 w-full rounded border px-2 py-1 font-mono" />
              </label>
              <label class="block">
                <span class="text-xs text-gray-600">显示名</span>
                <input
                  v-model="role.label"
                  :placeholder="DEFAULT_ROLE_LABELS[role.name] ?? ''"
                  class="mt-1 w-full rounded border px-2 py-1"
                />
              </label>
              <label class="block">
                <span class="text-xs text-gray-600">类型</span>
                <select
                  :value="role.seat.kind"
                  class="mt-1 w-full rounded border px-2 py-1"
                  @change="setKind(role.seat, ($event.target as HTMLSelectElement).value)"
                >
                  <option value="claude">claude</option>
                  <option value="copilot">copilot</option>
                </select>
              </label>
              <label v-if="role.seat.kind === 'claude'" class="block">
                <span class="text-xs text-gray-600">provider</span>
                <select v-model="role.seat.providerId" class="mt-1 w-full rounded border px-2 py-1">
                  <option value="">请选择</option>
                  <option v-if="unavailableProviderOption(role.seat, providers)" :value="role.seat.providerId" disabled>
                    {{ unavailableProviderOption(role.seat, providers) }}
                  </option>
                  <option v-for="p in providers" :key="p.id" :value="p.id" :disabled="!!p.problem">
                    {{ providerOption(p) }}
                  </option>
                </select>
                <span v-if="!creating" class="mt-1 block text-xs text-gray-500">
                  当前已固定：{{ role.seat.pinned || "—" }}
                </span>
                <span v-if="!readOnly" class="mt-1 block text-xs text-gray-700">
                  本次将固定：{{ willPin(role.seat, seatKey(i)) }}
                </span>
              </label>
              <label v-else class="block">
                <span class="text-xs text-gray-600">model（可选）</span>
                <input v-model="role.seat.model" class="mt-1 w-full rounded border px-2 py-1" />
              </label>
            </div>
            <label class="mt-2 block">
              <span class="text-xs text-gray-600">职责（内置角色可留空）</span>
              <textarea v-model="role.focus" rows="2" class="mt-1 w-full rounded border px-2 py-1 text-sm" />
            </label>
            <button
              v-if="form.roles.length > 1"
              type="button"
              class="mt-1 text-xs text-red-700 hover:underline"
              @click="removeRole(i)"
            >
              移除成员
            </button>
          </div>
        </div>

        <div class="grid grid-cols-2 gap-3 sm:grid-cols-5">
          <label class="block">
            <span class="text-sm text-gray-600">轮数<template v-if="limits">（≤ {{ limits.max_rounds }}）</template></span>
            <input v-model.number="form.max_rounds" type="number" min="1" class="mt-1 w-full rounded border px-2 py-1" />
          </label>
          <label class="block">
            <span class="text-sm text-gray-600">
              单轮超时 s<template v-if="limits">（≤ {{ limits.max_turn_timeout }}）</template>
            </span>
            <input v-model.number="form.turn_timeout" type="number" min="1" class="mt-1 w-full rounded border px-2 py-1" />
          </label>
          <label class="block">
            <span class="text-sm text-gray-600">
              总超时 s<template v-if="limits">（≤ {{ limits.max_total_timeout }}）</template>
            </span>
            <input v-model.number="form.total_timeout" type="number" min="1" class="mt-1 w-full rounded border px-2 py-1" />
          </label>
          <label class="block">
            <span class="text-sm text-gray-600">
              摘要超时 s<template v-if="limits">（≤ {{ limits.max_summary_timeout }}）</template>
            </span>
            <input
              v-model.number="form.summary_timeout"
              type="number"
              min="1"
              class="mt-1 w-full rounded border px-2 py-1"
            />
          </label>
          <label class="block">
            <span class="text-sm text-gray-600">
              启动超时 s<template v-if="limits">（≤ {{ limits.max_start_timeout }}）</template>
            </span>
            <input v-model.number="form.start_timeout" type="number" min="4" class="mt-1 w-full rounded border px-2 py-1" />
          </label>
        </div>
      </fieldset>

      <ul
        v-if="clientProblems.length || serverProblems.length"
        class="mt-3 list-disc rounded bg-red-50 py-2 pl-8 pr-3 text-sm text-red-700"
      >
        <li v-for="(problem, i) in [...clientProblems, ...serverProblems]" :key="i">{{ problem }}</li>
      </ul>

      <p v-if="!readOnly && pins" class="mt-3 rounded bg-green-50 px-3 py-2 text-sm text-green-700">
        校验通过。请核对上方各 claude 座位“本次将固定”的地址与模型，然后确认保存；如再修改表单需重新校验。
      </p>

      <div class="mt-4 flex gap-2">
        <button
          v-if="!readOnly"
          type="submit"
          class="rounded border border-blue-600 px-3 py-1.5 text-sm text-blue-700 hover:bg-blue-50 disabled:opacity-50"
          :disabled="busy || clientProblems.length > 0"
        >
          {{ busy && !pins ? "校验中…" : "校验" }}
        </button>
        <button
          v-if="!readOnly"
          type="button"
          class="rounded bg-blue-600 px-3 py-1.5 text-sm text-white hover:bg-blue-700 disabled:opacity-50"
          :disabled="busy || pins === null"
          @click="save"
        >
          {{ busy && pins ? "保存中…" : "确认保存" }}
        </button>
        <button
          type="button"
          class="rounded border px-3 py-1.5 text-sm text-gray-700"
          :disabled="busy"
          @click="closeForm"
        >
          {{ readOnly ? "关闭" : "取消" }}
        </button>
      </div>
    </form>
  </div>
</template>
