<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue"
import { AxiosError } from "axios"
import {
  type Pat,
  type PatCreate,
  type PatCreated,
  type PatScope,
  createPat,
  listPats,
  revokePat,
} from "../api/tokens"

const tokens = ref<Pat[]>([])
const loading = ref(false)
const error = ref("")

const createForm = reactive<PatCreate>({
  name: "",
  scope: "read",
  expires_days: null,
})
const creating = ref(false)

// The plaintext token is shown exactly once after creation.
const newlyCreated = ref<PatCreated | null>(null)
const copied = ref(false)

const revokingId = ref<number | null>(null)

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

function formatDate(value: string | null): string {
  if (!value) return "—"
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  return d.toLocaleString()
}

function statusLabel(pat: Pat): { text: string; cls: string } {
  if (pat.revoked_at) return { text: "已吊销", cls: "bg-gray-100 text-gray-500" }
  if (pat.expires_at && new Date(pat.expires_at).getTime() <= Date.now()) {
    return { text: "已过期", cls: "bg-amber-100 text-amber-700" }
  }
  return { text: "有效", cls: "bg-green-100 text-green-700" }
}

const sortedTokens = computed(() =>
  [...tokens.value].sort((a, b) => b.id - a.id),
)

async function load(): Promise<void> {
  loading.value = true
  error.value = ""
  try {
    tokens.value = await listPats()
  } catch (err) {
    error.value = describeError(err, "加载访问令牌失败")
  } finally {
    loading.value = false
  }
}

async function submitCreate(): Promise<void> {
  if (!createForm.name.trim()) return
  creating.value = true
  error.value = ""
  copied.value = false
  try {
    const payload: PatCreate = {
      name: createForm.name.trim(),
      scope: createForm.scope,
      expires_days: createForm.expires_days ? Number(createForm.expires_days) : null,
    }
    newlyCreated.value = await createPat(payload)
    createForm.name = ""
    createForm.scope = "read"
    createForm.expires_days = null
    await load()
  } catch (err) {
    error.value = describeError(err, "创建访问令牌失败")
  } finally {
    creating.value = false
  }
}

async function copyToken(): Promise<void> {
  if (!newlyCreated.value) return
  const text = newlyCreated.value.token
  // navigator.clipboard is only available in secure contexts (HTTPS/localhost).
  // Fall back to a hidden textarea + execCommand when served over plain HTTP.
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      copied.value = true
      return
    }
  } catch {
    // fall through to the legacy path
  }
  copied.value = legacyCopy(text)
  if (!copied.value) {
    error.value = "无法访问剪贴板，请手动选择并复制上方令牌。"
  }
}

function legacyCopy(text: string): boolean {
  const prevActive = document.activeElement as HTMLElement | null
  const ta = document.createElement("textarea")
  ta.value = text
  // Keep it in the viewport but invisible so selection works on all browsers
  // (off-screen textareas fail to copy on some, e.g. iOS Safari).
  ta.setAttribute("readonly", "")
  ta.style.position = "fixed"
  ta.style.top = "0"
  ta.style.left = "0"
  ta.style.width = "1px"
  ta.style.height = "1px"
  ta.style.padding = "0"
  ta.style.border = "none"
  ta.style.outline = "none"
  ta.style.boxShadow = "none"
  ta.style.background = "transparent"
  ta.style.opacity = "0"
  document.body.appendChild(ta)

  let ok = false
  try {
    ta.focus()
    ta.select()
    ta.setSelectionRange(0, text.length)
    ok = document.execCommand("copy")
  } catch {
    ok = false
  } finally {
    document.body.removeChild(ta)
    prevActive?.focus?.()
  }
  return ok
}

function dismissNewToken(): void {
  newlyCreated.value = null
  copied.value = false
}

function selectAll(event: MouseEvent): void {
  const el = event.currentTarget as Node
  const range = document.createRange()
  range.selectNodeContents(el)
  const sel = window.getSelection()
  sel?.removeAllRanges()
  sel?.addRange(range)
}

async function onRevoke(pat: Pat): Promise<void> {
  if (pat.revoked_at) return
  if (!window.confirm(`确定要吊销令牌「${pat.name}」吗？此操作不可撤销。`)) return
  revokingId.value = pat.id
  error.value = ""
  try {
    await revokePat(pat.id)
    await load()
  } catch (err) {
    error.value = describeError(err, "吊销失败")
  } finally {
    revokingId.value = null
  }
}

onMounted(load)

const scopeOptions: { value: PatScope; label: string; hint: string }[] = [
  { value: "read", label: "只读 (read)", hint: "仅可读取，无法修改数据" },
  { value: "write", label: "读写 (write)", hint: "可执行写操作，请谨慎授予" },
]
</script>

<template>
  <div class="max-w-4xl">
    <header class="mb-4">
      <h2 class="text-lg font-semibold text-gray-900">访问令牌 (PAT)</h2>
      <p class="mt-1 text-sm text-gray-500">
        个人访问令牌用于 CLI / TUI 等客户端以 Bearer 凭证访问 API。令牌仅在创建时显示一次，
        服务端只保存其哈希，请妥善保管并通过 HTTPS 使用。
      </p>
    </header>

    <p
      v-if="error"
      class="mb-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700"
    >
      {{ error }}
    </p>

    <!-- One-time plaintext token display -->
    <div
      v-if="newlyCreated"
      class="mb-6 rounded-md border border-green-300 bg-green-50 p-4"
    >
      <div class="flex items-start justify-between gap-3">
        <div class="min-w-0">
          <p class="text-sm font-medium text-green-800">
            令牌「{{ newlyCreated.name }}」已创建，请立即复制（不会再次显示）：
          </p>
          <code
            class="mt-2 block cursor-pointer overflow-x-auto rounded bg-white px-3 py-2 font-mono text-sm text-gray-800"
            title="点击全选"
            @click="selectAll"
          >{{ newlyCreated.token }}</code>
        </div>
        <div class="flex flex-shrink-0 flex-col gap-2">
          <button
            type="button"
            class="rounded-md bg-green-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-green-700"
            @click="copyToken"
          >
            {{ copied ? "已复制" : "复制" }}
          </button>
          <button
            type="button"
            class="rounded-md border border-gray-300 px-3 py-1.5 text-sm text-gray-600 hover:bg-gray-50"
            @click="dismissNewToken"
          >
            关闭
          </button>
        </div>
      </div>
    </div>

    <!-- Create form -->
    <form
      class="mb-8 rounded-md border border-gray-200 bg-white p-4"
      @submit.prevent="submitCreate"
    >
      <h3 class="mb-3 text-sm font-medium text-gray-700">新建令牌</h3>
      <div class="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <label class="block">
          <span class="text-sm text-gray-600">名称</span>
          <input
            v-model="createForm.name"
            type="text"
            required
            maxlength="255"
            placeholder="例如 laptop / tui"
            class="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          />
        </label>
        <label class="block">
          <span class="text-sm text-gray-600">作用域</span>
          <select
            v-model="createForm.scope"
            class="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          >
            <option v-for="opt in scopeOptions" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
          <span class="mt-1 block text-xs text-gray-400">
            {{ scopeOptions.find((o) => o.value === createForm.scope)?.hint }}
          </span>
        </label>
        <label class="block">
          <span class="text-sm text-gray-600">有效期（天，留空永不过期）</span>
          <input
            v-model="createForm.expires_days"
            type="number"
            min="1"
            placeholder="永不过期"
            class="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          />
        </label>
      </div>
      <div class="mt-4">
        <button
          type="submit"
          :disabled="creating || !createForm.name.trim()"
          class="rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {{ creating ? "创建中…" : "创建令牌" }}
        </button>
      </div>
    </form>

    <!-- Token list -->
    <div class="rounded-md border border-gray-200 bg-white">
      <div class="flex items-center justify-between border-b border-gray-100 px-4 py-3">
        <h3 class="text-sm font-medium text-gray-700">已有令牌</h3>
        <button
          type="button"
          class="text-sm text-blue-600 hover:text-blue-700"
          :disabled="loading"
          @click="load"
        >
          刷新
        </button>
      </div>

      <p v-if="loading" class="px-4 py-6 text-sm text-gray-400">加载中…</p>
      <p
        v-else-if="sortedTokens.length === 0"
        class="px-4 py-6 text-sm text-gray-400"
      >
        暂无令牌。
      </p>
      <table v-else class="w-full text-left text-sm">
        <thead class="text-xs text-gray-400">
          <tr class="border-b border-gray-100">
            <th class="px-4 py-2 font-medium">名称</th>
            <th class="px-4 py-2 font-medium">前缀</th>
            <th class="px-4 py-2 font-medium">作用域</th>
            <th class="px-4 py-2 font-medium">状态</th>
            <th class="px-4 py-2 font-medium">最近使用</th>
            <th class="px-4 py-2 font-medium">过期时间</th>
            <th class="px-4 py-2 font-medium text-right">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="pat in sortedTokens"
            :key="pat.id"
            class="border-b border-gray-50 last:border-0"
          >
            <td class="px-4 py-2 text-gray-800">{{ pat.name }}</td>
            <td class="px-4 py-2 font-mono text-xs text-gray-500">{{ pat.token_prefix }}…</td>
            <td class="px-4 py-2 text-gray-600">{{ pat.scope }}</td>
            <td class="px-4 py-2">
              <span
                class="inline-block rounded-full px-2 py-0.5 text-xs"
                :class="statusLabel(pat).cls"
              >
                {{ statusLabel(pat).text }}
              </span>
            </td>
            <td class="px-4 py-2 text-gray-500">{{ formatDate(pat.last_used_at) }}</td>
            <td class="px-4 py-2 text-gray-500">
              {{ pat.expires_at ? formatDate(pat.expires_at) : "永不过期" }}
            </td>
            <td class="px-4 py-2 text-right">
              <button
                v-if="!pat.revoked_at"
                type="button"
                :disabled="revokingId === pat.id"
                class="text-sm text-red-600 hover:text-red-700 disabled:opacity-50"
                @click="onRevoke(pat)"
              >
                {{ revokingId === pat.id ? "吊销中…" : "吊销" }}
              </button>
              <span v-else class="text-sm text-gray-300">—</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>
