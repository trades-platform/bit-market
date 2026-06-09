<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import { listLlmProviders, type LlmProvider } from "../api/llmProviders"
import { streamAiAnalysis, type AiEvent } from "../api/aiChat"
import { renderMarkdown } from "../utils/markdown"

interface ToolStep {
  name: string
  args: Record<string, unknown>
  ok: boolean | null
}
interface ChatTurn {
  role: "user" | "assistant"
  content: string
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

const canSend = computed(() => !streaming.value && input.value.trim().length > 0)
const hasConversation = computed(() => turns.value.length > 0)

onMounted(async () => {
  try {
    const all = await listLlmProviders()
    providers.value = all.filter((p) => p.enabled)
    const def = providers.value.find((p) => p.is_default) ?? providers.value[0]
    providerId.value = def?.id ?? null
  } catch {
    // Provider list is optional; the backend falls back to the default preset.
  }
})

function resetConversation() {
  if (streaming.value) return
  turns.value = []
  input.value = ""
  error.value = ""
}

function handleEvent(turn: ChatTurn, event: AiEvent) {
  switch (event.event) {
    case "status":
      turn.phase = String(event.data.phase ?? "")
      break
    case "tool_call":
      turn.steps.push({
        name: String(event.data.name ?? ""),
        args: (event.data.arguments as Record<string, unknown>) ?? {},
        ok: null,
      })
      break
    case "tool_result": {
      const name = String(event.data.name ?? "")
      const pending = [...turn.steps].reverse().find((s) => s.name === name && s.ok === null)
      if (pending) pending.ok = Boolean(event.data.ok)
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

  turns.value.push({ role: "user", content: question, steps: [], phase: "", failed: false, usage: null })
  const assistant: ChatTurn = {
    role: "assistant",
    content: "",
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
      { instrument_ids: [], messages: history, provider_id: providerId.value },
      (event) => handleEvent(assistant, event),
    )
  } catch (err) {
    assistant.failed = true
    error.value = err instanceof Error ? err.message : "分析失败"
  } finally {
    assistant.phase = ""
    streaming.value = false
  }
}

const phaseLabels: Record<string, string> = {
  thinking: "正在思考与获取数据…",
  finalizing: "正在生成结论…",
}
</script>

<template>
  <div class="flex h-full flex-col">
    <div class="mb-4 flex items-end justify-between gap-4">
      <div>
        <h1 class="text-2xl font-bold text-gray-900">AI 分析</h1>
      </div>
      <div class="flex items-center gap-2">
        <select
          v-model="providerId"
          :disabled="streaming || providers.length === 0"
          class="rounded-lg border border-gray-300 px-2.5 py-1.5 text-sm text-gray-700 focus:border-indigo-500 focus:outline-none focus:ring-1 focus:ring-indigo-500 disabled:bg-gray-50"
        >
          <option v-if="providers.length === 0" :value="null">默认模型</option>
          <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.name }}</option>
        </select>
        <button
          type="button"
          :disabled="streaming || !hasConversation"
          class="rounded-lg border border-gray-300 px-3 py-1.5 text-sm text-gray-600 hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-50"
          @click="resetConversation"
        >
          新对话
        </button>
      </div>
    </div>

    <div class="flex min-h-0 flex-1 flex-col">
      <div class="flex-1 space-y-4 overflow-y-auto rounded-lg border border-gray-200 bg-white p-4">
        <div v-for="(turn, idx) in turns" :key="idx" class="flex flex-col gap-1">
          <div
            v-if="turn.role === 'user'"
            class="self-end rounded-lg bg-indigo-600 px-3 py-2 text-sm text-white"
          >
            {{ turn.content }}
          </div>
          <div v-else class="self-start max-w-full">
            <div
              v-if="turn.steps.length"
              class="mb-1.5 space-y-1 rounded-md bg-gray-50 px-3 py-2 text-xs text-gray-600"
            >
              <div v-for="(step, sIdx) in turn.steps" :key="sIdx" class="flex items-center gap-1.5">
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
              </div>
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

      <form class="mt-3 flex gap-2" @submit.prevent="send">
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
