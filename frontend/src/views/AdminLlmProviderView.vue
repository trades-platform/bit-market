<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue"
import { AxiosError } from "axios"
import {
  type ConnectivityTestResult,
  type LlmProtocol,
  type LlmProvider,
  type LlmProviderCreate,
  type LlmProviderUpdate,
  createLlmProvider,
  deleteLlmProvider,
  listLlmProviders,
  setDefaultLlmProvider,
  testLlmProviderDraft,
  testLlmProviderSaved,
  updateLlmProvider,
} from "../api/llmProviders"
import {
  type AiSettings,
  getAiSettings,
  updateAiSettings,
} from "../api/aiSettings"
interface ProviderForm {
  name: string
  type: string
  protocol: LlmProtocol
  base_url: string
  api_key: string
  model: string
  temperature: number
  system_prompt: string
  is_default: boolean
  enabled: boolean
}

// Quick-fill suggestions for the type field. Any provider can be entered
// freely; matching a preset auto-fills its base URL and wire protocol.
const TYPE_PRESETS = [
  { value: "deepseek", label: "DeepSeek", base_url: "https://api.deepseek.com", protocol: "openai" as LlmProtocol },
  { value: "openai", label: "OpenAI", base_url: "https://api.openai.com/v1", protocol: "openai" as LlmProtocol },
  { value: "z-ai", label: "Z.ai", base_url: "https://api.z.ai/api/paas/v4", protocol: "openai" as LlmProtocol },
  { value: "claude", label: "Claude", base_url: "https://api.anthropic.com/v1", protocol: "anthropic" as LlmProtocol },
]

function emptyForm(): ProviderForm {
  return {
    name: "",
    type: "deepseek",
    protocol: "openai",
    base_url: "https://api.deepseek.com",
    api_key: "",
    model: "deepseek-chat",
    temperature: 0.7,
    system_prompt: "",
    is_default: false,
    enabled: true,
  }
}

const providers = ref<LlmProvider[]>([])
const loading = ref(false)
const error = ref("")
const createForm = reactive<ProviderForm>(emptyForm())
const creating = ref(false)

// Active sub-tab within the AI config page.
const activeTab = ref<"providers" | "settings">("providers")

// id of the preset being edited, or null. api_key is left blank to keep existing.
const editingId = ref<number | null>(null)
const editForm = reactive<ProviderForm>(emptyForm())
const savingEdit = ref(false)

const hasDefault = computed(() => providers.value.some((p) => p.is_default && p.enabled))

function describeError(err: unknown, fallback: string): string {
  if (err instanceof AxiosError) {
    const detail = err.response?.data?.detail
    if (typeof detail === "string") return detail
    // FastAPI validation errors return `detail` as an array of error objects.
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

async function load(): Promise<void> {
  loading.value = true
  error.value = ""
  try {
    providers.value = await listLlmProviders()
  } catch (err) {
    error.value = describeError(err, "加载 AI 配置失败")
  } finally {
    loading.value = false
  }
}

function onTypeChange(form: ProviderForm): void {
  const preset = TYPE_PRESETS.find((p) => p.value === form.type.trim())
  if (!preset) return
  if (!form.base_url) form.base_url = preset.base_url
  form.protocol = preset.protocol
}

// Connectivity-test state.
const createTest = reactive<{ running: boolean; result: ConnectivityTestResult | null }>({
  running: false,
  result: null,
})
const savedTesting = ref<number | null>(null)
const savedTestResults = reactive<Record<number, ConnectivityTestResult>>({})

// Only meaningful once a reachability test succeeded; "no" is a soft warning
// (the provider can still be saved, but AI analysis will not work).
function toolSupportBadge(
  result: ConnectivityTestResult,
): { label: string; class: string } | null {
  if (!result.ok) return null
  switch (result.tool_support) {
    case "yes":
      return { label: "支持工具调用", class: "text-green-700" }
    case "no":
      return { label: "不支持工具调用（AI 分析将不可用）", class: "text-amber-600" }
    default:
      return { label: "工具调用未知", class: "text-gray-500" }
  }
}

const createTestBadge = computed(() =>
  createTest.result ? toolSupportBadge(createTest.result) : null,
)
const savedTestBadges = computed(() =>
  Object.fromEntries(
    Object.entries(savedTestResults).map(([id, result]) => [id, toolSupportBadge(result)]),
  ),
)

async function testCreate(): Promise<void> {
  if (!createForm.base_url.trim() || !createForm.api_key || !createForm.model.trim()) {
    createTest.result = {
      ok: false,
      status: null,
      message: "请先填写 Base URL、API Key 和模型",
      tool_support: "unknown",
    }
    return
  }
  createTest.running = true
  createTest.result = null
  try {
    createTest.result = await testLlmProviderDraft({
      protocol: createForm.protocol,
      base_url: createForm.base_url,
      api_key: createForm.api_key,
      model: createForm.model,
    })
  } catch (err) {
    createTest.result = {
      ok: false,
      status: null,
      message: describeError(err, "测试失败"),
      tool_support: "unknown",
    }
  } finally {
    createTest.running = false
  }
}

async function testSaved(provider: LlmProvider): Promise<void> {
  savedTesting.value = provider.id
  delete savedTestResults[provider.id]
  try {
    savedTestResults[provider.id] = await testLlmProviderSaved(provider.id)
  } catch (err) {
    savedTestResults[provider.id] = {
      ok: false,
      status: null,
      message: describeError(err, "测试失败"),
      tool_support: "unknown",
    }
  } finally {
    savedTesting.value = null
  }
}

async function submitCreate(): Promise<void> {
  if (!createForm.name.trim() || !createForm.api_key || !createForm.model.trim()) return
  creating.value = true
  error.value = ""
  try {
    const payload: LlmProviderCreate = { ...createForm }
    await createLlmProvider(payload)
    Object.assign(createForm, emptyForm())
    await load()
  } catch (err) {
    error.value = describeError(err, "创建失败")
  } finally {
    creating.value = false
  }
}

function startEdit(provider: LlmProvider): void {
  editingId.value = provider.id
  Object.assign(editForm, {
    name: provider.name,
    type: provider.type,
    protocol: provider.protocol,
    base_url: provider.base_url,
    api_key: "", // blank = keep existing key
    model: provider.model,
    temperature: provider.temperature,
    system_prompt: provider.system_prompt,
    is_default: provider.is_default,
    enabled: provider.enabled,
  })
}

function cancelEdit(): void {
  editingId.value = null
}

async function submitEdit(): Promise<void> {
  if (editingId.value === null) return
  savingEdit.value = true
  error.value = ""
  try {
    const payload: LlmProviderUpdate = {
      name: editForm.name,
      type: editForm.type,
      protocol: editForm.protocol,
      base_url: editForm.base_url,
      model: editForm.model,
      temperature: editForm.temperature,
      system_prompt: editForm.system_prompt,
      is_default: editForm.is_default,
      enabled: editForm.enabled,
    }
    // Only send api_key when the admin typed a replacement.
    if (editForm.api_key) payload.api_key = editForm.api_key
    await updateLlmProvider(editingId.value, payload)
    editingId.value = null
    await load()
  } catch (err) {
    error.value = describeError(err, "保存失败")
  } finally {
    savingEdit.value = false
  }
}

async function makeDefault(provider: LlmProvider): Promise<void> {
  error.value = ""
  try {
    await setDefaultLlmProvider(provider.id)
    await load()
  } catch (err) {
    error.value = describeError(err, "设为默认失败")
  }
}

async function remove(provider: LlmProvider): Promise<void> {
  if (!window.confirm(`删除配置 “${provider.name}”？`)) return
  error.value = ""
  try {
    await deleteLlmProvider(provider.id)
    await load()
  } catch (err) {
    error.value = describeError(err, "删除失败")
  }
}

// Global AI analysis settings (singleton).
const settingsForm = reactive<AiSettings>({
  max_tool_rounds: 12,
  tool_timeout_seconds: 20,
  max_instruments: 25,
  max_tokens: 4096,
  max_retries: 6,
  updated_at: null,
})
const settingsLoading = ref(false)
const settingsSaving = ref(false)
const settingsError = ref("")
const settingsSaved = ref(false)

async function loadSettings(): Promise<void> {
  settingsLoading.value = true
  settingsError.value = ""
  try {
    Object.assign(settingsForm, await getAiSettings())
  } catch (err) {
    settingsError.value = describeError(err, "加载全局设置失败")
  } finally {
    settingsLoading.value = false
  }
}

async function saveSettings(): Promise<void> {
  settingsSaving.value = true
  settingsError.value = ""
  settingsSaved.value = false
  try {
    Object.assign(
      settingsForm,
      await updateAiSettings({
        max_tool_rounds: settingsForm.max_tool_rounds,
        tool_timeout_seconds: settingsForm.tool_timeout_seconds,
        max_instruments: settingsForm.max_instruments,
        max_tokens: settingsForm.max_tokens,
        max_retries: settingsForm.max_retries,
      }),
    )
    settingsSaved.value = true
  } catch (err) {
    settingsError.value = describeError(err, "保存全局设置失败")
  } finally {
    settingsSaving.value = false
  }
}

onMounted(() => {
  void load()
  void loadSettings()
})
</script>

<template>
  <div>
    <datalist id="llm-type-presets">
      <option v-for="p in TYPE_PRESETS" :key="p.value" :value="p.value">{{ p.label }}</option>
    </datalist>

    <div class="mb-4 flex gap-1 border-b border-gray-200">
      <button
        type="button"
        class="-mb-px border-b-2 px-4 py-2 text-sm font-medium"
        :class="
          activeTab === 'providers'
            ? 'border-blue-600 text-blue-700'
            : 'border-transparent text-gray-500 hover:text-gray-700'
        "
        @click="activeTab = 'providers'"
      >
        AI 模型配置
      </button>
      <button
        type="button"
        class="-mb-px border-b-2 px-4 py-2 text-sm font-medium"
        :class="
          activeTab === 'settings'
            ? 'border-blue-600 text-blue-700'
            : 'border-transparent text-gray-500 hover:text-gray-700'
        "
        @click="activeTab = 'settings'"
      >
        全局 AI 设置
      </button>
    </div>

    <div v-show="activeTab === 'providers'">
      <p v-if="error" class="mb-3 rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>
      <p
        v-if="!loading && !hasDefault && providers.length > 0"
        class="mb-3 rounded bg-amber-50 px-3 py-2 text-sm text-amber-800"
      >
        当前没有启用的默认配置，未指定模型的分析请求将无法运行。
      </p>

    <!-- Create form -->
    <section class="mb-6 rounded-lg border border-gray-200 p-4">
      <h3 class="mb-3 text-sm font-medium text-gray-900">新增配置</h3>
      <form class="grid grid-cols-1 gap-3 sm:grid-cols-2" @submit.prevent="submitCreate">
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">名称</span>
          <input
            v-model="createForm.name"
            class="rounded border border-gray-300 px-2 py-1"
            placeholder="如 DeepSeek 对话"
            required
          />
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">类型</span>
          <input
            v-model="createForm.type"
            list="llm-type-presets"
            class="rounded border border-gray-300 px-2 py-1"
            placeholder="deepseek / openai / z-ai …"
            required
            @change="onTypeChange(createForm)"
          />
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">协议</span>
          <select v-model="createForm.protocol" class="rounded border border-gray-300 px-2 py-1">
            <option value="openai">OpenAI 兼容</option>
            <option value="anthropic">Claude (Anthropic)</option>
          </select>
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">Base URL</span>
          <input
            v-model="createForm.base_url"
            class="rounded border border-gray-300 px-2 py-1"
            required
          />
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">模型</span>
          <input
            v-model="createForm.model"
            class="rounded border border-gray-300 px-2 py-1"
            placeholder="deepseek-chat"
            required
          />
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">API Key</span>
          <input
            v-model="createForm.api_key"
            type="password"
            class="rounded border border-gray-300 px-2 py-1"
            autocomplete="new-password"
            required
          />
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">Temperature</span>
          <input
            v-model.number="createForm.temperature"
            type="number"
            step="0.1"
            min="0"
            max="2"
            class="rounded border border-gray-300 px-2 py-1"
          />
        </label>
        <label class="flex flex-col text-sm sm:col-span-2">
          <span class="mb-1 text-gray-700">System Prompt</span>
          <textarea
            v-model="createForm.system_prompt"
            rows="2"
            class="rounded border border-gray-300 px-2 py-1"
            placeholder="可选，定义助手的角色与风格"
          />
        </label>
        <div class="flex items-center gap-4 text-sm sm:col-span-2">
          <label class="flex items-center gap-1">
            <input v-model="createForm.is_default" type="checkbox" /> 设为默认
          </label>
          <label class="flex items-center gap-1">
            <input v-model="createForm.enabled" type="checkbox" /> 启用
          </label>
          <button
            type="button"
            :disabled="createTest.running"
            class="ml-auto rounded border border-gray-300 px-4 py-1.5 disabled:opacity-50"
            @click="testCreate"
          >
            {{ createTest.running ? "测试中…" : "测试连通" }}
          </button>
          <button
            type="submit"
            :disabled="creating"
            class="rounded bg-blue-600 px-4 py-1.5 text-white disabled:opacity-50"
          >
            {{ creating ? "创建中…" : "创建" }}
          </button>
        </div>
        <p
          v-if="createTest.result"
          class="text-sm sm:col-span-2"
          :class="createTest.result.ok ? 'text-green-700' : 'text-red-700'"
        >
          {{ createTest.result.ok ? "✓" : "✗" }} {{ createTest.result.message }}
          <span
            v-if="createTestBadge"
            class="ml-2"
            :class="createTestBadge.class"
          >· {{ createTestBadge.label }}</span>
        </p>
      </form>
    </section>

    <!-- List -->
    <section>
      <p v-if="loading" class="text-sm text-gray-500">加载中…</p>
      <p v-else-if="providers.length === 0" class="text-sm text-gray-500">暂无配置。</p>
      <ul v-else class="space-y-3">
        <li
          v-for="p in providers"
          :key="p.id"
          class="rounded-lg border border-gray-200 p-4"
        >
          <template v-if="editingId === p.id">
            <form class="grid grid-cols-1 gap-3 sm:grid-cols-2" @submit.prevent="submitEdit">
              <label class="flex flex-col text-sm">
                <span class="mb-1 text-gray-700">名称</span>
                <input v-model="editForm.name" class="rounded border border-gray-300 px-2 py-1" required />
              </label>
              <label class="flex flex-col text-sm">
                <span class="mb-1 text-gray-700">类型</span>
                <input
                  v-model="editForm.type"
                  list="llm-type-presets"
                  class="rounded border border-gray-300 px-2 py-1"
                  placeholder="deepseek / openai / z-ai …"
                  required
                />
              </label>
              <label class="flex flex-col text-sm">
                <span class="mb-1 text-gray-700">协议</span>
                <select v-model="editForm.protocol" class="rounded border border-gray-300 px-2 py-1">
                  <option value="openai">OpenAI 兼容</option>
                  <option value="anthropic">Claude (Anthropic)</option>
                </select>
              </label>
              <label class="flex flex-col text-sm">
                <span class="mb-1 text-gray-700">Base URL</span>
                <input v-model="editForm.base_url" class="rounded border border-gray-300 px-2 py-1" required />
              </label>
              <label class="flex flex-col text-sm">
                <span class="mb-1 text-gray-700">模型</span>
                <input v-model="editForm.model" class="rounded border border-gray-300 px-2 py-1" required />
              </label>
              <label class="flex flex-col text-sm">
                <span class="mb-1 text-gray-700">API Key（留空保留原值，当前 {{ p.key_hint || "未设置" }}）</span>
                <input
                  v-model="editForm.api_key"
                  type="password"
                  class="rounded border border-gray-300 px-2 py-1"
                  autocomplete="new-password"
                  placeholder="留空则不修改"
                />
              </label>
              <label class="flex flex-col text-sm">
                <span class="mb-1 text-gray-700">Temperature</span>
                <input
                  v-model.number="editForm.temperature"
                  type="number"
                  step="0.1"
                  min="0"
                  max="2"
                  class="rounded border border-gray-300 px-2 py-1"
                />
              </label>
              <label class="flex flex-col text-sm sm:col-span-2">
                <span class="mb-1 text-gray-700">System Prompt</span>
                <textarea
                  v-model="editForm.system_prompt"
                  rows="2"
                  class="rounded border border-gray-300 px-2 py-1"
                />
              </label>
              <div class="flex items-center gap-4 text-sm sm:col-span-2">
                <label class="flex items-center gap-1">
                  <input v-model="editForm.is_default" type="checkbox" /> 默认
                </label>
                <label class="flex items-center gap-1">
                  <input v-model="editForm.enabled" type="checkbox" /> 启用
                </label>
                <div class="ml-auto flex gap-2">
                  <button type="button" class="rounded border px-3 py-1.5" @click="cancelEdit">取消</button>
                  <button
                    type="submit"
                    :disabled="savingEdit"
                    class="rounded bg-blue-600 px-3 py-1.5 text-white disabled:opacity-50"
                  >
                    {{ savingEdit ? "保存中…" : "保存" }}
                  </button>
                </div>
              </div>
            </form>
          </template>
          <template v-else>
            <div class="flex items-start justify-between gap-4">
              <div>
                <div class="flex items-center gap-2">
                  <span class="font-medium text-gray-900">{{ p.name }}</span>
                  <span
                    v-if="p.is_default"
                    class="rounded bg-blue-100 px-1.5 py-0.5 text-xs text-blue-700"
                  >默认</span>
                  <span
                    v-if="!p.enabled"
                    class="rounded bg-gray-100 px-1.5 py-0.5 text-xs text-gray-500"
                  >已停用</span>
                </div>
                <p class="mt-1 text-sm text-gray-600">
                  {{ p.type }} · {{ p.protocol }} · {{ p.model }} · temp {{ p.temperature }} · key {{ p.key_hint || "—" }}
                </p>
                <p class="text-xs text-gray-400">{{ p.base_url }}</p>
                <p
                  v-if="savedTestResults[p.id]"
                  class="mt-1 text-sm"
                  :class="savedTestResults[p.id].ok ? 'text-green-700' : 'text-red-700'"
                >
                  {{ savedTestResults[p.id].ok ? "✓" : "✗" }} {{ savedTestResults[p.id].message }}
                  <span
                    v-if="savedTestBadges[p.id]"
                    class="ml-2"
                    :class="savedTestBadges[p.id]!.class"
                  >· {{ savedTestBadges[p.id]!.label }}</span>
                </p>
              </div>
              <div class="flex shrink-0 gap-2 text-sm">
                <button
                  :disabled="savedTesting === p.id"
                  class="rounded border px-3 py-1 disabled:opacity-50"
                  @click="testSaved(p)"
                >
                  {{ savedTesting === p.id ? "测试中…" : "测试" }}
                </button>
                <button
                  v-if="!p.is_default && p.enabled"
                  class="rounded border px-3 py-1 text-blue-700"
                  @click="makeDefault(p)"
                >
                  设为默认
                </button>
                <button class="rounded border px-3 py-1" @click="startEdit(p)">编辑</button>
                <button class="rounded border border-red-200 px-3 py-1 text-red-600" @click="remove(p)">
                  删除
                </button>
              </div>
            </div>
          </template>
        </li>
      </ul>
    </section>
    </div>

    <!-- Global AI analysis settings -->
    <section v-show="activeTab === 'settings'" class="rounded-lg border border-gray-200 p-4">
      <h3 class="mb-1 text-sm font-medium text-gray-900">全局 AI 设置</h3>
      <p class="mb-3 text-sm text-gray-600">
        控制智能分析的运行上限，作用于所有标的分析请求。
      </p>
      <p v-if="settingsError" class="mb-3 rounded bg-red-50 px-3 py-2 text-sm text-red-700">
        {{ settingsError }}
      </p>
      <p v-if="settingsLoading" class="text-sm text-gray-500">加载中…</p>
      <form v-else class="grid grid-cols-1 gap-3 sm:grid-cols-3" @submit.prevent="saveSettings">
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">最大工具调用轮数</span>
          <input
            v-model.number="settingsForm.max_tool_rounds"
            type="number"
            min="1"
            max="50"
            class="rounded border border-gray-300 px-2 py-1"
          />
          <span class="mt-1 text-xs text-gray-400">1–50</span>
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">单工具超时（秒）</span>
          <input
            v-model.number="settingsForm.tool_timeout_seconds"
            type="number"
            min="1"
            max="300"
            class="rounded border border-gray-300 px-2 py-1"
          />
          <span class="mt-1 text-xs text-gray-400">1–300</span>
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">单次最大标的数</span>
          <input
            v-model.number="settingsForm.max_instruments"
            type="number"
            min="1"
            max="200"
            class="rounded border border-gray-300 px-2 py-1"
          />
          <span class="mt-1 text-xs text-gray-400">1–200</span>
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">单次回复最大 token 数</span>
          <input
            v-model.number="settingsForm.max_tokens"
            type="number"
            min="256"
            max="32768"
            class="rounded border border-gray-300 px-2 py-1"
          />
          <span class="mt-1 text-xs text-gray-400">256–32768</span>
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">provider 限流重试次数</span>
          <input
            v-model.number="settingsForm.max_retries"
            type="number"
            min="0"
            max="10"
            class="rounded border border-gray-300 px-2 py-1"
          />
          <span class="mt-1 text-xs text-gray-400">0–10（遇 429 退避重试）</span>
        </label>
        <div class="flex items-center gap-3 sm:col-span-3">
          <button
            type="submit"
            :disabled="settingsSaving"
            class="rounded bg-blue-600 px-4 py-1.5 text-sm text-white disabled:opacity-50"
          >
            {{ settingsSaving ? "保存中…" : "保存设置" }}
          </button>
          <span v-if="settingsSaved" class="text-sm text-green-700">✓ 已保存</span>
        </div>
      </form>
    </section>
  </div>
</template>
