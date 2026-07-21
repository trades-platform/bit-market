<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue"
import { AxiosError } from "axios"
import {
  type EmailConfig,
  type EmailSecurity,
  createEmailConfig,
  deleteEmailConfig,
  listEmailConfigs,
  setDefaultEmailConfig,
  testEmailConfig,
  updateEmailConfig,
} from "../api/emailConfigs"

interface ConfigForm {
  name: string
  smtp_host: string
  smtp_port: number
  smtp_username: string
  smtp_from: string
  security: EmailSecurity
  recipients: string[]
  is_default: boolean
}

function emptyForm(): ConfigForm {
  return {
    name: "",
    smtp_host: "",
    smtp_port: 587,
    smtp_username: "",
    smtp_from: "",
    security: "starttls",
    recipients: [""],
    is_default: false,
  }
}

const configs = ref<EmailConfig[]>([])
const loading = ref(false)
const loaded = ref(false)
const error = ref("")

// Shared create/edit form. editingId === null means "creating".
const editingId = ref<number | null>(null)
const form = reactive<ConfigForm>(emptyForm())
// Blank keeps the stored password (on edit); required-ish on create.
const password = ref("")
const passwordHint = ref("")
const saving = ref(false)
const formError = ref("")

// Per-config connectivity test state.
const testTo = reactive<Record<number, string>>({})
const testing = ref<number | null>(null)
const testResults = reactive<Record<number, { ok: boolean; message: string }>>({})

const isEditing = computed(() => editingId.value !== null)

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

async function load(): Promise<void> {
  loading.value = true
  error.value = ""
  try {
    configs.value = await listEmailConfigs()
    loaded.value = true
  } catch (err) {
    error.value = describeError(err, "加载邮件配置失败")
  } finally {
    loading.value = false
  }
}

function resetForm(): void {
  editingId.value = null
  Object.assign(form, emptyForm())
  password.value = ""
  passwordHint.value = ""
  formError.value = ""
}

function startEdit(cfg: EmailConfig): void {
  editingId.value = cfg.id
  form.name = cfg.name
  form.smtp_host = cfg.smtp_host
  form.smtp_port = cfg.smtp_port
  form.smtp_username = cfg.smtp_username
  form.smtp_from = cfg.smtp_from
  form.security = cfg.security
  form.recipients = cfg.recipients.length > 0 ? [...cfg.recipients] : [""]
  form.is_default = cfg.is_default
  password.value = ""
  passwordHint.value = cfg.password_hint
  formError.value = ""
}

function addRecipient(): void {
  form.recipients.push("")
}

function removeRecipient(index: number): void {
  form.recipients.splice(index, 1)
  if (form.recipients.length === 0) form.recipients.push("")
}

async function save(): Promise<void> {
  saving.value = true
  formError.value = ""
  const recipients = form.recipients.map((r) => r.trim()).filter(Boolean)
  try {
    if (editingId.value === null) {
      await createEmailConfig({
        name: form.name,
        smtp_host: form.smtp_host,
        smtp_port: form.smtp_port,
        smtp_username: form.smtp_username,
        smtp_password: password.value || undefined,
        security: form.security,
        smtp_from: form.smtp_from,
        recipients,
        is_default: form.is_default,
      })
    } else {
      await updateEmailConfig(editingId.value, {
        name: form.name,
        smtp_host: form.smtp_host,
        smtp_port: form.smtp_port,
        smtp_username: form.smtp_username,
        smtp_password: password.value || undefined,
        security: form.security,
        smtp_from: form.smtp_from,
        recipients,
        is_default: form.is_default,
      })
    }
    resetForm()
    await load()
  } catch (err) {
    formError.value = describeError(err, "保存邮件配置失败")
  } finally {
    saving.value = false
  }
}

async function makeDefault(cfg: EmailConfig): Promise<void> {
  try {
    await setDefaultEmailConfig(cfg.id)
    await load()
  } catch (err) {
    error.value = describeError(err, "设为默认失败")
  }
}

async function remove(cfg: EmailConfig): Promise<void> {
  if (!window.confirm(`确认删除邮件配置「${cfg.name}」？`)) return
  try {
    await deleteEmailConfig(cfg.id)
    if (editingId.value === cfg.id) resetForm()
    await load()
  } catch (err) {
    error.value = describeError(err, "删除失败")
  }
}

async function sendTest(cfg: EmailConfig): Promise<void> {
  testing.value = cfg.id
  delete testResults[cfg.id]
  try {
    testResults[cfg.id] = await testEmailConfig(cfg.id, (testTo[cfg.id] || "").trim() || undefined)
  } catch (err) {
    testResults[cfg.id] = { ok: false, message: describeError(err, "发送测试邮件失败") }
  } finally {
    testing.value = null
  }
}

const securityLabel: Record<EmailSecurity, string> = {
  starttls: "STARTTLS",
  ssl: "隐式 TLS",
  none: "不加密",
}

onMounted(() => {
  void load()
})
</script>

<template>
  <section class="space-y-6">
    <div>
      <h3 class="mb-1 text-sm font-medium text-gray-900">邮件通知配置</h3>
      <p class="text-sm text-gray-600">
        可维护多个 SMTP 配置；定时任务 <code>email</code> 通道默认使用「默认」配置，
        也可在任务参数中用 <code>email_config</code> 指定某个配置名。
      </p>
    </div>

    <p v-if="error" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>
    <p v-if="loading" class="text-sm text-gray-500">加载中…</p>

    <!-- Existing configs -->
    <div v-if="loaded" class="space-y-3">
      <p v-if="configs.length === 0" class="text-sm text-gray-500">尚无邮件配置，请在下方新建。</p>
      <div
        v-for="cfg in configs"
        :key="cfg.id"
        class="rounded-lg border border-gray-200 p-4"
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <span class="font-medium text-gray-900">{{ cfg.name }}</span>
            <span
              v-if="cfg.is_default"
              class="rounded bg-blue-100 px-2 py-0.5 text-xs text-blue-700"
              >默认</span
            >
          </div>
          <div class="flex flex-wrap gap-2">
            <button
              v-if="!cfg.is_default"
              type="button"
              class="rounded border border-gray-300 px-3 py-1 text-sm text-gray-700 hover:bg-gray-50"
              @click="makeDefault(cfg)"
            >
              设为默认
            </button>
            <button
              type="button"
              class="rounded border border-gray-300 px-3 py-1 text-sm text-blue-700 hover:bg-blue-50"
              @click="startEdit(cfg)"
            >
              编辑
            </button>
            <button
              type="button"
              class="rounded border border-red-300 px-3 py-1 text-sm text-red-700 hover:bg-red-50"
              @click="remove(cfg)"
            >
              删除
            </button>
          </div>
        </div>
        <dl class="mt-2 grid grid-cols-1 gap-x-6 gap-y-1 text-sm text-gray-600 sm:grid-cols-2">
          <div><span class="text-gray-400">服务器：</span>{{ cfg.smtp_host || "（未设置）" }}:{{ cfg.smtp_port }}</div>
          <div><span class="text-gray-400">加密：</span>{{ securityLabel[cfg.security] }}</div>
          <div><span class="text-gray-400">用户名：</span>{{ cfg.smtp_username || "—" }}</div>
          <div><span class="text-gray-400">发件人：</span>{{ cfg.smtp_from || cfg.smtp_username || "—" }}</div>
          <div class="sm:col-span-2">
            <span class="text-gray-400">收件人：</span>{{ cfg.recipients.join("，") || "—" }}
          </div>
        </dl>
        <div class="mt-3 flex flex-wrap items-center gap-2 border-t border-gray-100 pt-3">
          <input
            v-model="testTo[cfg.id]"
            type="email"
            placeholder="测试收件人（留空用默认）"
            class="min-w-56 flex-1 rounded border border-gray-300 px-2 py-1 text-sm"
          />
          <button
            type="button"
            :disabled="testing === cfg.id"
            class="rounded border border-blue-600 px-3 py-1 text-sm text-blue-700 hover:bg-blue-50 disabled:opacity-50"
            @click="sendTest(cfg)"
          >
            {{ testing === cfg.id ? "发送中…" : "发送测试邮件" }}
          </button>
          <span class="text-xs text-gray-400">测试使用已保存配置</span>
        </div>
        <p
          v-if="testResults[cfg.id]"
          :class="[
            'mt-2 rounded px-3 py-2 text-sm',
            testResults[cfg.id].ok ? 'bg-green-50 text-green-700' : 'bg-red-50 text-red-700',
          ]"
        >
          {{ testResults[cfg.id].ok ? "✓ " : "✗ " }}{{ testResults[cfg.id].message }}
        </p>
      </div>
    </div>
    <div v-else-if="!loading" class="text-sm text-gray-600">
      <p class="mb-2">无法加载现有配置，为避免误操作暂不能编辑。</p>
      <button
        type="button"
        class="rounded border border-gray-300 px-3 py-1 text-sm text-blue-700 hover:bg-blue-50"
        @click="load"
      >
        重试加载
      </button>
    </div>

    <!-- Create / edit form -->
    <section v-if="loaded" class="rounded-lg border border-gray-200 p-4">
      <h4 class="mb-3 text-sm font-medium text-gray-900">
        {{ isEditing ? "编辑配置" : "新建配置" }}
      </h4>
      <p v-if="formError" class="mb-3 rounded bg-red-50 px-3 py-2 text-sm text-red-700">
        {{ formError }}
      </p>
      <form class="grid grid-cols-1 gap-3 sm:grid-cols-2" @submit.prevent="save">
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">名称</span>
          <input
            v-model.trim="form.name"
            type="text"
            required
            placeholder="如 主邮箱 / 告警专用"
            class="rounded border border-gray-300 px-2 py-1"
          />
        </label>
        <label class="flex items-center gap-2 text-sm sm:mt-6">
          <input v-model="form.is_default" type="checkbox" class="rounded border-gray-300" />
          <span class="text-gray-700">设为默认配置</span>
        </label>
        <label class="flex flex-col text-sm sm:col-span-2">
          <span class="mb-1 text-gray-700">SMTP 主机</span>
          <input
            v-model.trim="form.smtp_host"
            type="text"
            placeholder="smtp.example.com"
            class="rounded border border-gray-300 px-2 py-1"
          />
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">端口</span>
          <input
            v-model.number="form.smtp_port"
            type="number"
            min="1"
            max="65535"
            class="rounded border border-gray-300 px-2 py-1"
          />
          <span class="mt-1 text-xs text-gray-400">STARTTLS 常用 587 / 隐式 TLS 用 465 / 无加密 25</span>
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">连接加密</span>
          <select v-model="form.security" class="rounded border border-gray-300 px-2 py-1">
            <option value="starttls">STARTTLS（587）</option>
            <option value="ssl">隐式 TLS / SSL（465）</option>
            <option value="none">不加密</option>
          </select>
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">用户名</span>
          <input
            v-model.trim="form.smtp_username"
            type="text"
            autocomplete="off"
            class="rounded border border-gray-300 px-2 py-1"
          />
        </label>
        <label class="flex flex-col text-sm">
          <span class="mb-1 text-gray-700">密码</span>
          <input
            v-model="password"
            type="password"
            autocomplete="new-password"
            :placeholder="passwordHint ? `已保存 ${passwordHint}，留空则不变` : '输入 SMTP 密码'"
            class="rounded border border-gray-300 px-2 py-1"
          />
        </label>
        <label class="flex flex-col text-sm sm:col-span-2">
          <span class="mb-1 text-gray-700">发件人地址（From）</span>
          <input
            v-model.trim="form.smtp_from"
            type="text"
            placeholder="alerts@example.com（留空则用用户名）"
            class="rounded border border-gray-300 px-2 py-1"
          />
        </label>

        <div class="sm:col-span-2">
          <span class="mb-1 block text-sm text-gray-700">默认收件人</span>
          <div class="flex flex-col gap-2">
            <div v-for="(_, index) in form.recipients" :key="index" class="flex items-center gap-2">
              <input
                v-model.trim="form.recipients[index]"
                type="email"
                placeholder="name@example.com"
                class="flex-1 rounded border border-gray-300 px-2 py-1 text-sm"
              />
              <button
                type="button"
                class="rounded border border-gray-300 px-2 py-1 text-sm text-gray-600 hover:bg-gray-50"
                @click="removeRecipient(index)"
              >
                删除
              </button>
            </div>
          </div>
          <button
            type="button"
            class="mt-2 rounded border border-gray-300 px-3 py-1 text-sm text-blue-700 hover:bg-blue-50"
            @click="addRecipient"
          >
            + 添加收件人
          </button>
        </div>

        <div class="flex items-center gap-3 sm:col-span-2">
          <button
            type="submit"
            :disabled="saving"
            class="rounded bg-blue-600 px-4 py-1.5 text-sm text-white disabled:opacity-50"
          >
            {{ saving ? "保存中…" : isEditing ? "保存修改" : "新建配置" }}
          </button>
          <button
            v-if="isEditing"
            type="button"
            class="rounded border border-gray-300 px-4 py-1.5 text-sm text-gray-700 hover:bg-gray-50"
            @click="resetForm"
          >
            取消
          </button>
        </div>
      </form>
    </section>
  </section>
</template>
