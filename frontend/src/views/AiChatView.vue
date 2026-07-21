<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import { listLlmProviders, type LlmProvider } from "../api/llmProviders"
import { streamAiAnalysis, type AiEvent } from "../api/aiChat"
import {
  deleteConversation,
  getConversation,
  listConversations,
  updateConversation,
  type ConversationMode,
  type ConversationSummary,
} from "../api/conversations"
import { renderMarkdown } from "../utils/markdown"

interface ToolStep {
  name: string
  args: Record<string, unknown>
  ok: boolean | null
  result: unknown
}
interface ChatTurn {
  role: "user" | "assistant"
  content: string
  reasoning: string
  steps: ToolStep[]
  phase: string
  failed: boolean
  usage: { prompt_tokens: number; completion_tokens: number; total_tokens: number } | null
}

const providers = ref<LlmProvider[]>([])
const providerId = ref<number | null>(null)

const turns = ref<ChatTurn[]>([])
const input = ref("")
const streaming = ref(false)
const error = ref("")

// Conversation history.
const conversations = ref<ConversationSummary[]>([])
const activeId = ref<number | null>(null)

const canSend = computed(() => !streaming.value && input.value.trim().length > 0)

async function refreshConversations() {
  try {
    conversations.value = await listConversations()
  } catch {
    // History is best-effort; a failure just leaves the sidebar empty.
  }
}

onMounted(async () => {
  try {
    const all = await listLlmProviders()
    providers.value = all.filter((p) => p.enabled)
    const def = providers.value.find((p) => p.is_default) ?? providers.value[0]
    providerId.value = def?.id ?? null
  } catch {
    // Provider list is optional; the backend falls back to the default preset.
  }
  await refreshConversations()
})

function resetConversation() {
  if (streaming.value) return
  turns.value = []
  input.value = ""
  error.value = ""
  activeId.value = null
}

async function openConversation(id: number) {
  if (streaming.value || id === activeId.value) return
  try {
    const detail = await getConversation(id)
    turns.value = detail.messages.map((m) => ({
      role: m.role,
      content: m.content,
      reasoning: "",
      steps: [],
      phase: "",
      failed: false,
      usage: null,
    }))
    activeId.value = id
    error.value = ""
  } catch {
    error.value = "无法加载该对话"
  }
}

async function setMode(conv: ConversationSummary, mode: ConversationMode) {
  try {
    const updated = await updateConversation(conv.id, { mode })
    conv.mode = updated.mode
  } catch {
    error.value = "更新失败"
  }
}

async function renameConversation(conv: ConversationSummary) {
  const title = window.prompt("重命名对话", conv.title)?.trim()
  if (!title || title === conv.title) return
  try {
    const updated = await updateConversation(conv.id, { title })
    conv.title = updated.title
  } catch {
    error.value = "重命名失败"
  }
}

async function removeConversation(id: number) {
  if (streaming.value) return
  try {
    await deleteConversation(id)
    conversations.value = conversations.value.filter((c) => c.id !== id)
    if (activeId.value === id) resetConversation()
  } catch {
    error.value = "删除失败"
  }
}

function handleEvent(turn: ChatTurn, event: AiEvent) {
  switch (event.event) {
    case "conversation":
      activeId.value = Number(event.data.id ?? activeId.value)
      break
    case "status":
      turn.phase = String(event.data.phase ?? "")
      break
    case "reasoning":
      turn.reasoning += String(event.data.text ?? "")
      break
    case "tool_call":
      turn.steps.push({
        name: String(event.data.name ?? ""),
        args: (event.data.arguments as Record<string, unknown>) ?? {},
        ok: null,
        result: null,
      })
      break
    case "tool_result": {
      const name = String(event.data.name ?? "")
      const pending = [...turn.steps].reverse().find((s) => s.name === name && s.ok === null)
      if (pending) {
        pending.ok = Boolean(event.data.ok)
        pending.result = event.data.result ?? null
      }
      break
    }
    case "token":
      turn.content += String(event.data.text ?? "")
      break
    case "error":
      turn.failed = true
      error.value = String(event.data.message ?? "分析失败")
      break
    case "done":
      turn.phase = ""
      turn.usage =
        (event.data.usage as ChatTurn["usage"]) ?? null
      break
  }
}

async function send() {
  if (!canSend.value) return
  const question = input.value.trim()
  input.value = ""
  error.value = ""

  turns.value.push({ role: "user", content: question, reasoning: "", steps: [], phase: "", failed: false, usage: null })
  const assistant: ChatTurn = {
    role: "assistant",
    content: "",
    reasoning: "",
    steps: [],
    phase: "thinking",
    failed: false,
    usage: null,
  }
  turns.value.push(assistant)

  const history = turns.value
    .filter((t) => t !== assistant && t.content.trim().length > 0)
    .map((t) => ({ role: t.role, content: t.content }))

  streaming.value = true
  try {
    await streamAiAnalysis(
      {
        instrument_ids: [],
        messages: history,
        provider_id: providerId.value,
        conversation_id: activeId.value,
      },
      (event) => handleEvent(assistant, event),
    )
  } catch (err) {
    assistant.failed = true
    error.value = err instanceof Error ? err.message : "分析失败"
  } finally {
    assistant.phase = ""
    streaming.value = false
    // A completed turn updates the stored thread's title / order.
    if (!assistant.failed) await refreshConversations()
  }
}

const phaseLabels: Record<string, string> = {
  thinking: "正在思考与获取数据…",
  finalizing: "正在生成结论…",
}
</script>

<template>
  <div class="flex h-full flex-col">
    <!-- Model selector on mobile (the sidebar carries it on ≥sm). -->
    <div class="mb-2 sm:hidden">
      <select
        v-model="providerId"
        :disabled="streaming || providers.length === 0"
        class="w-full rounded-lg border border-gray-300 px-2.5 py-1.5 text-sm text-gray-700 focus:border-indigo-500 focus:outline-none focus:ring-1 focus:ring-indigo-500 disabled:bg-gray-50"
      >
        <option v-if="providers.length === 0" :value="null">默认模型</option>
        <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.name }}</option>
      </select>
    </div>

    <div class="flex min-h-0 flex-1 gap-3">
      <!-- History sidebar -->
      <aside class="hidden w-48 shrink-0 flex-col overflow-y-auto rounded-lg border border-gray-200 bg-white p-2 sm:flex">
        <select
          v-model="providerId"
          :disabled="streaming || providers.length === 0"
          class="mb-2 w-full rounded-md border border-gray-300 px-2 py-1 text-xs text-gray-700 focus:border-indigo-500 focus:outline-none focus:ring-1 focus:ring-indigo-500 disabled:bg-gray-50"
        >
          <option v-if="providers.length === 0" :value="null">默认模型</option>
          <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.name }}</option>
        </select>
        <button
          type="button"
          :disabled="streaming"
          class="mb-2 rounded-md border border-dashed border-gray-300 px-2 py-1.5 text-sm text-gray-600 hover:bg-gray-50 disabled:opacity-50"
          @click="resetConversation"
        >
          ＋ 新对话
        </button>
        <p v-if="conversations.length === 0" class="px-2 py-4 text-center text-xs text-gray-400">
          还没有历史对话
        </p>
        <ul class="space-y-0.5">
          <li
            v-for="conv in conversations"
            :key="conv.id"
            class="group flex items-center gap-1 rounded-md px-2 py-1.5 text-sm"
            :class="conv.id === activeId ? 'bg-indigo-50 text-indigo-700' : 'text-gray-700 hover:bg-gray-50'"
          >
            <button
              type="button"
              class="min-w-0 flex-1 truncate text-left"
              :title="conv.title"
              @click="openConversation(conv.id)"
            >
              {{ conv.title || "未命名对话" }}
            </button>
            <span
              class="shrink-0 rounded px-1 text-[10px]"
              :class="conv.mode === 'deep' ? 'bg-purple-100 text-purple-700' : 'bg-gray-100 text-gray-500'"
              :title="conv.mode === 'deep' ? '深度' : '快速'"
              role="button"
              @click="setMode(conv, conv.mode === 'deep' ? 'quick' : 'deep')"
            >{{ conv.mode === 'deep' ? '深' : '快' }}</span>
            <button
              type="button"
              class="shrink-0 text-xs text-gray-300 hover:text-gray-600 group-hover:text-gray-400"
              title="重命名"
              @click="renameConversation(conv)"
            >✎</button>
            <button
              type="button"
              class="shrink-0 text-xs text-gray-300 hover:text-red-500 group-hover:text-gray-400"
              title="删除"
              @click="removeConversation(conv.id)"
            >✕</button>
          </li>
        </ul>
      </aside>

      <div class="flex min-h-0 flex-1 flex-col">
        <div class="flex-1 space-y-3 overflow-y-auto rounded-lg border border-gray-200 bg-white p-3">
          <div v-for="(turn, idx) in turns" :key="idx" class="flex flex-col gap-1">
            <div
              v-if="turn.role === 'user'"
              class="self-end rounded-lg bg-indigo-600 px-3 py-2 text-sm text-white"
            >
              {{ turn.content }}
            </div>
            <div v-else class="self-start max-w-full">
              <details
                v-if="turn.reasoning"
                class="mb-1.5 rounded-md bg-amber-50 px-3 py-2 text-xs text-amber-800"
              >
                <summary class="cursor-pointer select-none font-medium">思考过程</summary>
                <pre class="mt-1 whitespace-pre-wrap break-words font-sans text-amber-900">{{ turn.reasoning }}</pre>
              </details>
              <div
                v-if="turn.steps.length"
                class="mb-1.5 space-y-1 rounded-md bg-gray-50 px-3 py-2 text-xs text-gray-600"
              >
                <details v-for="(step, sIdx) in turn.steps" :key="sIdx">
                  <summary class="flex cursor-pointer select-none items-center gap-1.5">
                    <span
                      class="inline-block h-1.5 w-1.5 rounded-full"
                      :class="
                        step.ok === null
                          ? 'bg-amber-400'
                          : step.ok
                            ? 'bg-emerald-500'
                            : 'bg-red-500'
                      "
                    ></span>
                    <span class="font-medium">{{ step.name }}</span>
                    <span class="truncate text-gray-400">{{ JSON.stringify(step.args) }}</span>
                  </summary>
                  <pre
                    v-if="step.result !== null"
                    class="mt-1 max-h-64 overflow-auto whitespace-pre-wrap break-words rounded bg-white p-2 text-[11px] text-gray-700"
                  >{{ JSON.stringify(step.result, null, 2) }}</pre>
                </details>
              </div>
              <div class="rounded-lg bg-gray-100 px-3 py-2 text-sm text-gray-800">
                <div v-if="turn.content" class="markdown-body" v-html="renderMarkdown(turn.content)"></div>
                <span v-else-if="turn.phase" class="text-gray-400">
                  {{ phaseLabels[turn.phase] ?? "处理中…" }}
                </span>
                <span v-else-if="turn.failed" class="text-red-500">分析中断</span>
              </div>
              <div
                v-if="turn.usage"
                class="mt-0.5 text-right text-[11px] text-gray-400"
                :title="`输入 ${turn.usage.prompt_tokens} · 输出 ${turn.usage.completion_tokens}`"
              >
                {{ turn.usage.total_tokens }} tokens
              </div>
            </div>
          </div>
        </div>

        <p v-if="error" class="mt-2 text-sm text-red-600">{{ error }}</p>

        <form class="mt-2 flex gap-2" @submit.prevent="send">
          <input
            v-model="input"
            type="text"
            placeholder="输入你的问题…"
            :disabled="streaming"
            class="flex-1 rounded-lg border border-gray-300 px-3 py-2 text-sm focus:border-indigo-500 focus:outline-none focus:ring-1 focus:ring-indigo-500 disabled:bg-gray-50"
          />
          <button
            type="submit"
            :disabled="!canSend"
            class="rounded-lg bg-indigo-600 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-700 disabled:cursor-not-allowed disabled:bg-gray-300"
          >
            {{ streaming ? "分析中…" : "发送" }}
          </button>
        </form>
      </div>
    </div>
  </div>
</template>

<style scoped>
.markdown-body {
  line-height: 1.6;
  word-break: break-word;
}
.markdown-body :deep(h1),
.markdown-body :deep(h2),
.markdown-body :deep(h3),
.markdown-body :deep(h4) {
  font-weight: 600;
  line-height: 1.3;
  margin: 0.6em 0 0.3em;
}
.markdown-body :deep(h1) {
  font-size: 1.15rem;
}
.markdown-body :deep(h2) {
  font-size: 1.05rem;
}
.markdown-body :deep(h3),
.markdown-body :deep(h4) {
  font-size: 1rem;
}
.markdown-body :deep(p) {
  margin: 0.4em 0;
}
.markdown-body :deep(p:first-child),
.markdown-body :deep(h1:first-child),
.markdown-body :deep(h2:first-child),
.markdown-body :deep(h3:first-child) {
  margin-top: 0;
}
.markdown-body :deep(p:last-child),
.markdown-body :deep(ul:last-child),
.markdown-body :deep(ol:last-child) {
  margin-bottom: 0;
}
.markdown-body :deep(ul),
.markdown-body :deep(ol) {
  margin: 0.4em 0;
  padding-left: 1.4em;
}
.markdown-body :deep(ul) {
  list-style: disc;
}
.markdown-body :deep(ol) {
  list-style: decimal;
}
.markdown-body :deep(li) {
  margin: 0.15em 0;
}
.markdown-body :deep(strong) {
  font-weight: 600;
}
.markdown-body :deep(em) {
  font-style: italic;
}
.markdown-body :deep(a) {
  color: #4f46e5;
  text-decoration: underline;
}
.markdown-body :deep(code) {
  background: rgba(15, 23, 42, 0.08);
  border-radius: 4px;
  padding: 0.1em 0.35em;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.85em;
}
.markdown-body :deep(pre) {
  background: #0f172a;
  color: #e2e8f0;
  border-radius: 8px;
  padding: 0.75em 0.9em;
  overflow-x: auto;
  margin: 0.5em 0;
}
.markdown-body :deep(pre code) {
  background: transparent;
  color: inherit;
  padding: 0;
  font-size: 0.85em;
}
.markdown-body :deep(table) {
  border-collapse: collapse;
  width: 100%;
  margin: 0.5em 0;
  font-size: 0.85em;
}
.markdown-body :deep(th),
.markdown-body :deep(td) {
  border: 1px solid #e2e8f0;
  padding: 0.35em 0.6em;
  text-align: left;
}
.markdown-body :deep(th) {
  background: #f8fafc;
  font-weight: 600;
}
.markdown-body :deep(tbody tr:nth-child(even)) {
  background: #fafafa;
}
</style>
