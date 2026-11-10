<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, useId, watch } from "vue"
import { type Instrument, type InstrumentType, listInstrumentPage } from "../../api/instruments"
import { fetchQuote } from "../../api/quote"
import { poolNameState } from "../../composables/usePoolNames"
import {
  INSTRUMENT_TYPE_LABELS,
  codeFormatHint,
  inferInstrumentType,
  quoteDomainOf,
  resolvableCode,
} from "../../utils/instrumentCode"

/** An entry the user chose to add, with the name it showed (null when none is known). */
export interface PoolCandidate {
  type: InstrumentType
  code: string
  name: string | null
}

// One input for adding pool entries: type ahead over the user's catalog (code or name), or a code
// typed in full — checked against its type's format and named off the quote chain when the catalog
// lacks it. Same look as GroupCombobox; ARIA 1.2 combobox/listbox semantics.
const props = defineProps<{
  /** Codes already in the list (candidates are marked 已添加). */
  existing: ReadonlySet<string>
  /** Adds the entry; false when it was refused (e.g. a duplicate), which keeps the input as is. */
  tryAdd: (entry: PoolCandidate) => boolean
}>()

const SEARCH_DELAY_MS = 250
const MAX_CANDIDATES = 8

type Hint =
  | { kind: "idle" }
  | { kind: "checking"; code: string }
  | { kind: "found"; code: string; name: string; source: "catalog" | "quote" }
  | { kind: "notfound"; code: string }
  | { kind: "failed"; code: string }
  | { kind: "unsupported" }
  | { kind: "invalid"; message: string }

const id = useId()
const listId = `${id}-list`
const hintId = `${id}-hint`
const optionId = (i: number) => `${id}-opt-${i}`

const input = ref<HTMLInputElement | null>(null)
const text = shallowRef("")
const type = shallowRef<InstrumentType>("etf")
/** The user chose the type by hand; until then it follows the typed code's shape. */
const typeTouched = shallowRef(false)
const candidates = shallowRef<Instrument[]>([])
const searching = shallowRef(false)
const searched = shallowRef(false)
const open = shallowRef(false)
const activeIndex = shallowRef(-1)
const hint = shallowRef<Hint>({ kind: "idle" })

let searchTimer: ReturnType<typeof setTimeout> | null = null
let searchController: AbortController | null = null
let quoteController: AbortController | null = null
let generation = 0

const typedCode = computed(() =>
  codeFormatHint(type.value) ? resolvableCode(type.value, text.value) : text.value.trim() || null,
)
/** The catalog row for exactly the typed code, if the search returned it. */
const exactCandidate = computed(() => {
  const code = typedCode.value
  if (!code) return null
  return candidates.value.find((c) => c.code.toUpperCase() === code.toUpperCase()) ?? null
})
const listVisible = computed(() => open.value && text.value.trim() !== "" && (candidates.value.length > 0 || searched.value))

function cancelPending(): void {
  if (searchTimer) clearTimeout(searchTimer)
  searchTimer = null
  searchController?.abort()
  searchController = null
  quoteController?.abort()
  quoteController = null
}

/** (Re)start the debounced search for the current text and type; the newest one wins. */
function scheduleSearch(): void {
  const q = text.value.trim()
  generation += 1
  cancelPending()
  activeIndex.value = -1
  hint.value = { kind: "idle" }
  if (!q) {
    candidates.value = []
    searching.value = false
    searched.value = false
    open.value = false
    return
  }
  searching.value = true
  const mine = generation
  const preferType = type.value
  searchTimer = setTimeout(() => void search(q, preferType, mine), SEARCH_DELAY_MS)
}

watch(text, (value) => {
  // Digits say their type at once. Letters may just as well be a name fragment ("ETF", "TCL"),
  // so 美股 is only inferred once the search has found nothing (see describeTyped).
  if (!typeTouched.value) {
    const inferred = inferInstrumentType(value)
    if (inferred && inferred !== "us_stock") type.value = inferred
  }
  if (value.trim()) open.value = true
  scheduleSearch()
})

// The type steers the ranking (and the typed code's check), so a new type searches again.
watch(type, () => {
  if (text.value.trim()) scheduleSearch()
})

/**
 * Candidates come ranked by the server -- code equal > code prefix > name prefix > other match,
 * the selected type first within a rank -- before the page is cut, so the best matches are never
 * the ones left out. Their order is kept as is.
 */
async function search(q: string, preferType: InstrumentType, mine: number): Promise<void> {
  const controller = new AbortController()
  searchController = controller
  try {
    const page = await listInstrumentPage(
      { q, page_size: MAX_CANDIDATES, sort: "relevance", prefer_type: preferType },
      controller.signal,
    )
    if (mine !== generation) return
    candidates.value = page.items
  } catch {
    if (mine !== generation) return
    candidates.value = []
  } finally {
    if (mine === generation) {
      searching.value = false
      searched.value = true
    }
  }
  if (mine === generation) await describeTyped(mine)
}

/** The hint under the input for a code typed in full: its catalog or quote name, or why not. */
async function describeTyped(mine: number): Promise<void> {
  quoteController?.abort()
  quoteController = null
  const exact = exactCandidate.value
  if (exact) {
    hint.value = { kind: "found", code: exact.code, name: exact.name, source: "catalog" }
    return
  }
  if (
    !typeTouched.value &&
    !candidates.value.length &&
    type.value !== "us_stock" &&
    inferInstrumentType(text.value) === "us_stock"
  ) {
    type.value = "us_stock" // nothing matched: a ticker to add by hand; the type watcher re-runs this
    return
  }
  const code = typedCode.value
  if (!code) {
    hint.value = { kind: "idle" }
    return
  }
  const domain = quoteDomainOf(type.value)
  if (!domain) {
    hint.value = { kind: "unsupported" }
    return
  }
  const cached = poolNameState(type.value, code)
  if (cached?.status === "ok") {
    hint.value = { kind: "found", code, name: cached.name, source: "quote" }
    return
  }
  hint.value = { kind: "checking", code }
  const controller = new AbortController()
  quoteController = controller
  try {
    const { quotes } = await fetchQuote([code], domain, controller.signal)
    if (mine !== generation || controller.signal.aborted || typedCode.value !== code) return
    const name = quotes[code]?.name?.trim()
    hint.value = name ? { kind: "found", code, name, source: "quote" } : { kind: "notfound", code }
  } catch {
    if (mine !== generation || controller.signal.aborted) return
    hint.value = { kind: "failed", code }
  }
}

function reset(): void {
  text.value = ""
  typeTouched.value = false
  open.value = false
  void nextTick(() => input.value?.focus())
}

function pick(item: Instrument): void {
  type.value = item.type
  if (props.tryAdd({ type: item.type, code: item.code, name: item.name || null })) {
    reset()
  } else {
    open.value = false
  }
}

/** Enter / 添加: the highlighted candidate, else the catalog row for the typed code, else the code as typed. */
function confirm(): void {
  if (listVisible.value && activeIndex.value >= 0 && candidates.value[activeIndex.value]) {
    pick(candidates.value[activeIndex.value])
    return
  }
  if (exactCandidate.value) {
    pick(exactCandidate.value)
    return
  }
  if (!text.value.trim()) return
  const code = typedCode.value
  if (!code && candidates.value.length) {
    // A name fragment, not a code: point at the first match rather than guessing.
    open.value = true
    move(1)
    return
  }
  if (!code) {
    hint.value = {
      kind: "invalid",
      message: `代码格式不符：${INSTRUMENT_TYPE_LABELS[type.value]}代码应为${codeFormatHint(type.value)}`,
    }
    return
  }
  const current = hint.value
  const name = current.kind === "found" && current.code === code ? current.name : null
  if (props.tryAdd({ type: type.value, code, name })) reset()
}

function move(delta: 1 | -1): void {
  const n = candidates.value.length
  if (!n) return
  open.value = true
  activeIndex.value = activeIndex.value < 0 ? (delta > 0 ? 0 : n - 1) : (activeIndex.value + delta + n) % n
  void nextTick(() => document.getElementById(optionId(activeIndex.value))?.scrollIntoView({ block: "nearest" }))
}

function onKeydown(ev: KeyboardEvent): void {
  if (ev.isComposing) return
  if (ev.key === "ArrowDown") {
    ev.preventDefault()
    move(1)
  } else if (ev.key === "ArrowUp") {
    ev.preventDefault()
    move(-1)
  } else if (ev.key === "Enter") {
    ev.preventDefault() // never submits the surrounding form
    confirm()
  } else if (ev.key === "Escape" && listVisible.value) {
    ev.preventDefault()
    ev.stopPropagation()
    open.value = false
    activeIndex.value = -1
  }
}

function onFocus(): void {
  if (text.value.trim()) open.value = true
}

function onBlur(): void {
  // Delay so a click on an option registers before the list closes.
  window.setTimeout(() => {
    open.value = false
    activeIndex.value = -1
  }, 120)
}

function onTypeChange(ev: Event): void {
  type.value = (ev.target as HTMLSelectElement).value as InstrumentType
  typeTouched.value = true
}

onBeforeUnmount(cancelPending)
</script>

<template>
  <div class="space-y-1">
    <div class="flex flex-wrap items-start gap-2">
      <select
        :value="type"
        aria-label="标的类型"
        class="rounded border border-gray-300 px-2 py-2 text-sm"
        @change="onTypeChange"
      >
        <option v-for="(label, value) in INSTRUMENT_TYPE_LABELS" :key="value" :value="value">{{ label }}</option>
      </select>
      <div class="relative min-w-0 flex-1 basis-48">
        <input
          ref="input"
          v-model="text"
          type="text"
          role="combobox"
          aria-label="添加标的：输入代码或名称"
          aria-autocomplete="list"
          :aria-expanded="listVisible"
          :aria-controls="listId"
          :aria-activedescendant="listVisible && activeIndex >= 0 ? optionId(activeIndex) : undefined"
          :aria-describedby="hintId"
          autocomplete="off"
          spellcheck="false"
          placeholder="输入代码或名称，回车添加…"
          class="w-full rounded border border-gray-300 px-3 py-2 text-sm"
          @keydown="onKeydown"
          @focus="onFocus"
          @blur="onBlur"
        />
        <ul
          v-show="listVisible"
          :id="listId"
          role="listbox"
          aria-label="标的管理中的匹配标的"
          class="absolute z-20 mt-1 max-h-56 w-full overflow-auto rounded border border-gray-200 bg-white py-1 shadow-lg"
        >
          <li
            v-for="(item, i) in candidates"
            :id="optionId(i)"
            :key="`${item.type}:${item.code}`"
            role="option"
            :aria-selected="i === activeIndex"
            :aria-disabled="existing.has(item.code) || undefined"
            :class="[
              'flex cursor-pointer items-center gap-2 px-3 py-1.5 text-sm',
              i === activeIndex ? 'bg-blue-50 text-blue-700' : 'hover:bg-blue-50',
              existing.has(item.code) ? 'text-gray-400' : i === activeIndex ? '' : 'text-gray-700',
            ]"
            @mousedown.prevent="pick(item)"
            @mousemove="activeIndex = i"
          >
            <span class="shrink-0 font-mono">{{ item.code }}</span>
            <span class="min-w-0 flex-1 break-words">{{ item.name }}</span>
            <span class="shrink-0 text-xs text-gray-400">{{ INSTRUMENT_TYPE_LABELS[item.type] ?? item.type }}</span>
            <span v-if="existing.has(item.code)" class="shrink-0 text-xs text-gray-400">已添加</span>
          </li>
          <li v-if="!candidates.length" role="presentation" class="px-3 py-1.5 text-sm text-gray-400">
            {{ searching ? "搜索中…" : "标的管理中没有匹配；输入完整代码可直接添加" }}
          </li>
        </ul>
      </div>
      <button type="button" class="rounded border border-gray-300 px-3 py-2 text-sm text-gray-700" @mousedown.prevent @click="confirm">
        添加
      </button>
    </div>
    <p :id="hintId" class="min-h-4 text-xs" aria-live="polite">
      <template v-if="hint.kind === 'checking'"><span class="text-gray-400">正在查询 {{ hint.code }} 的名称…</span></template>
      <template v-else-if="hint.kind === 'found'">
        <span class="font-mono">{{ hint.code }}</span> → <span class="text-gray-800">{{ hint.name }}</span>
        <span class="text-gray-400">{{ hint.source === "catalog" ? "（标的管理）" : "" }}</span>
      </template>
      <span v-else-if="hint.kind === 'notfound'" class="text-amber-700">未找到 {{ hint.code }} 的名称，仍可添加</span>
      <span v-else-if="hint.kind === 'failed'" class="text-amber-700">名称查询失败，仍可添加 {{ hint.code }}</span>
      <span v-else-if="hint.kind === 'unsupported'" class="text-gray-400">该类型无法查询名称，仍可添加</span>
      <span v-else-if="hint.kind === 'invalid'" class="text-red-600">{{ hint.message }}</span>
    </p>
  </div>
</template>
