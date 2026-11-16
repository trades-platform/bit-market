<script setup lang="ts">
import { computed, shallowRef, watch } from "vue"
import type { PoolEntry, StrategyPreset } from "../../api/strategies"
import {
  currentPoolNamesSession,
  poolNameState,
  poolNamesSession,
  rememberName,
  usePoolNames,
} from "../../composables/usePoolNames"
import { MAX_POOL_CODE_LENGTH, INSTRUMENT_TYPE_LABELS as TYPE_LABELS } from "../../utils/instrumentCode"
import PoolCodeCombobox, { type PoolCandidate } from "./PoolCodeCombobox.vue"

// Edits a strategy pool's ordered members (the order is the ranking's tie-break order).
const props = defineProps<{
  /** Presets whose default pool can be copied in (names for the signed-in user, from meta). */
  presets: StrategyPreset[]
}>()
const model = defineModel<PoolEntry[]>({ required: true })

const importPresetKey = shallowRef("")
const notice = shallowRef("")
const { resolveNames } = usePoolNames({ share: true })

// A new sign-in session starts with an empty cache: look the names up again.
watch(
  () => [model.value, poolNamesSession()] as const,
  ([codes]) => {
    if (codes.length) void resolveNames(codes)
  },
  { immediate: true },
)

/** What to show for an entry's name while/after it is looked up. */
function nameOf(entry: PoolEntry): { text: string; muted: boolean; title?: string } {
  const state = poolNameState(entry.type, entry.code)
  if (state?.status === "ok") return { text: state.name, muted: false }
  if (state?.status === "loading") return { text: "…", muted: true, title: "名称加载中" }
  if (state?.status === "missing") return { text: "未找到名称", muted: true }
  if (state?.status === "unavailable") return { text: "—", muted: true, title: "名称暂时查询不到，重新打开编辑器时再试" }
  if (state?.status === "invalid") return { text: "—", muted: true, title: "代码无效" }
  return { text: "—", muted: true }
}

const codeSet = computed(() => new Set(model.value.map((e) => e.code)))

/** Replace the members with a copy of a preset's default pool. */
function importPreset(): void {
  const preset = props.presets.find((p) => p.key === importPresetKey.value)
  if (!preset) return
  const origin = currentPoolNamesSession()
  for (const m of preset.pool) rememberName(origin, m.type, m.code, m.name, { weak: true })
  model.value = preset.pool.map((m) => ({ type: m.type, code: m.code }))
  notice.value = `已导入「${preset.label}」的预设池 ${preset.pool.length} 个标的（副本，可调整顺序与成员）`
}

/** Append an entry; false (with a notice) when its code is blank or already listed. */
function addEntry(entry: PoolCandidate): boolean {
  const code = entry.code.trim()
  if (!code) return false
  if (code.length > MAX_POOL_CODE_LENGTH) {
    notice.value = `代码过长（最多 ${MAX_POOL_CODE_LENGTH} 位）`
    return false
  }
  if (codeSet.value.has(code)) {
    notice.value = `${code} 已在列表中`
    return false
  }
  notice.value = ""
  rememberName(entry.origin, entry.type, code, entry.name)
  model.value = [...model.value, { type: entry.type, code }]
  return true
}

function removeAt(i: number): void {
  const codes = [...model.value]
  codes.splice(i, 1)
  model.value = codes
}

function move(i: number, delta: -1 | 1): void {
  const j = i + delta
  const codes = [...model.value]
  if (j < 0 || j >= codes.length) return
  ;[codes[i], codes[j]] = [codes[j], codes[i]]
  model.value = codes
}
</script>

<template>
  <div class="space-y-3 text-sm">
    <div class="flex flex-wrap items-center gap-2">
      <select v-model="importPresetKey" class="rounded border border-gray-300 px-2 py-1.5 text-xs">
        <option value="">选择预设…</option>
        <option v-for="p in presets" :key="p.key" :value="p.key">{{ p.label }}（{{ p.key }}）</option>
      </select>
      <button
        type="button"
        class="rounded border border-gray-300 px-3 py-1.5 text-xs text-gray-700 disabled:opacity-50"
        :disabled="!importPresetKey"
        @click="importPreset"
      >
        导入预设池（替换列表）
      </button>
    </div>

    <ol v-if="model.length" class="divide-y divide-gray-100 rounded border border-gray-200">
      <li v-for="(entry, i) in model" :key="entry.code" class="flex items-center gap-2 px-3 py-1.5">
        <span class="w-6 shrink-0 text-xs text-gray-400">{{ i + 1 }}</span>
        <!-- w-0: a long name must not widen the dialog's min-content width; on a narrow screen the
             name wraps under the code instead of being cut to a couple of characters. -->
        <span class="flex w-0 flex-1 flex-wrap items-baseline gap-x-2">
          <span class="font-mono">{{ entry.code }}</span>
          <span
            :class="nameOf(entry).muted ? 'text-xs text-gray-400' : 'text-gray-700'"
            :title="nameOf(entry).title"
          >{{ nameOf(entry).text }}</span>
        </span>
        <span class="shrink-0 text-xs text-gray-500">{{ TYPE_LABELS[entry.type] ?? entry.type }}</span>
        <span class="flex shrink-0 gap-1">
          <button type="button" class="rounded px-1.5 text-gray-500 hover:bg-gray-100 disabled:opacity-30" :disabled="i === 0" title="上移" @click="move(i, -1)">↑</button>
          <button type="button" class="rounded px-1.5 text-gray-500 hover:bg-gray-100 disabled:opacity-30" :disabled="i === model.length - 1" title="下移" @click="move(i, 1)">↓</button>
          <button type="button" class="rounded px-1.5 text-red-500 hover:bg-red-50" title="移除" @click="removeAt(i)">✕</button>
        </span>
      </li>
    </ol>
    <p v-else class="text-xs text-gray-400">列表为空：输入代码或名称添加，或导入预设池。</p>

    <PoolCodeCombobox :existing="codeSet" :try-add="addEntry" />
    <p class="text-xs text-gray-500">顺序即同分时的优先顺序。</p>
    <p v-if="notice" class="text-xs text-gray-600">{{ notice }}</p>
  </div>
</template>
