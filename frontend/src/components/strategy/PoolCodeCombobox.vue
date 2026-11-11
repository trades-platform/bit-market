<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, useId, watch } from "vue"
import { type Instrument, type InstrumentType, listInstrumentPage } from "../../api/instruments"
import {
  type PoolNamesSession,
  currentPoolNamesSession,
  isCurrentPoolNamesSession,
  useInheritedPoolNames,
} from "../../composables/usePoolNames"
import {
  INSTRUMENT_TYPE_LABELS,
  MAX_POOL_CODE_LENGTH,
  codeFormatHint,
  inferInstrumentType,
  poolCodeOf,
  quoteDomainOf,
} from "../../utils/instrumentCode"

/** An entry the user chose to add, with the name it showed (null when none is known). */
export interface PoolCandidate {
  type: InstrumentType
  code: string
  name: string | null
  /** The sign-in session the name was learnt in (see `rememberName`). */
  origin: PoolNamesSession
}

// One input for adding pool entries: type ahead over the user's 标的管理 (code or name), or a code
// typed in full -- checked against its type's format and named through the same bounded
// pool-names lookup as the list rows (never /market/quote). Same look as GroupCombobox; ARIA 1.2
// combobox/listbox semantics. The list floats in <body> (fixed, flipped above the input when there
// is more room there) so a scrolling dialog cannot clip it -- and closes once the input itself is
// scrolled out of sight, by the window or by any clipping ancestor.
const props = defineProps<{
  /** Codes already in the list (candidates are marked 已添加). */
  existing: ReadonlySet<string>
  /** Adds the entry; false when it was refused (e.g. a duplicate), which keeps the input as is. */
  tryAdd: (entry: PoolCandidate) => boolean
}>()

const SEARCH_DELAY_MS = 250
const MAX_CANDIDATES = 8
const LIST_MAX_HEIGHT = 224
/** Below the input unless less than this is left there and more above. */
const LIST_PREFER_BELOW = 192
/** Less room than one option on either side: no list at all. */
const LIST_MIN_HEIGHT = 36
const BLUR_CLOSE_MS = 120

type Hint =
  | { kind: "idle" }
  | { kind: "checking"; code: string }
  | { kind: "found"; code: string; name: string; source: "catalog" | "lookup"; origin: PoolNamesSession }
  | { kind: "notfound"; code: string }
  | { kind: "failed"; code: string }
  | { kind: "unsupported" }
  | { kind: "invalid"; message: string }

const id = useId()
const listId = `${id}-list`
const hintId = `${id}-hint`
const optionId = (i: number) => `${id}-opt-${i}`

// The editor's own consumer when inside one: an unavailable name is asked once per editor mount.
const { lookupName } = useInheritedPoolNames()

const input = ref<HTMLInputElement | null>(null)
const text = shallowRef("")
const type = shallowRef<InstrumentType>("etf")
/** The user chose the type by hand; until then it follows the typed code's shape. */
const typeTouched = shallowRef(false)
/** Candidates for the *current* text and type only: cleared the moment either changes. */
const candidates = shallowRef<Instrument[]>([])
const searching = shallowRef(false)
const searched = shallowRef(false)
const open = shallowRef(false)
const activeIndex = shallowRef(-1)
const hint = shallowRef<Hint>({ kind: "idle" })
const listStyle = shallowRef<Record<string, string>>({})

let searchTimer: ReturnType<typeof setTimeout> | null = null
let searchController: AbortController | null = null
let blurTimer: ReturnType<typeof setTimeout> | null = null
/** Bumped by every new query and by unmounting: an answer for an older one is dropped. */
let generation = 0
/**
 * Enter pressed while the search for this generation was still running: confirm once it lands.
 * Withdrawn by Esc, leaving the input and unmounting -- the user no longer asks for it.
 */
let confirmFor: number | null = null
/** The sign-in session the current candidates were found in. */
let candidatesOrigin: PoolNamesSession = currentPoolNamesSession()

const typedCode = computed(() => poolCodeOf(type.value, text.value))
/** The candidate row for exactly the typed code, if the search returned it. */
const exactCandidate = computed(() => {
  const code = typedCode.value
  if (!code) return null
  return candidates.value.find((c) => c.code.toUpperCase() === code.toUpperCase()) ?? null
})
/** The first candidate whose *name* contains the text: the text is likely a name, not a code. */
const nameMatchIndex = computed(() => {
  const q = text.value.trim().toLowerCase()
  return q ? candidates.value.findIndex((c) => c.name.toLowerCase().includes(q)) : -1
})
const listVisible = computed(() => open.value && text.value.trim() !== "" && (candidates.value.length > 0 || searched.value || searching.value))

function cancelPending(): void {
  if (searchTimer) clearTimeout(searchTimer)
  searchTimer = null
  searchController?.abort()
  searchController = null
}

/** (Re)start the debounced search for the current text and type; the newest one wins. */
function scheduleSearch(): void {
  const q = text.value.trim()
  generation += 1
  cancelPending()
  confirmFor = null
  // Nothing from an older query may be picked or confirmed while the new one runs.
  candidates.value = []
  searched.value = false
  activeIndex.value = -1
  hint.value = { kind: "idle" }
  if (!q) {
    searching.value = false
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
  const origin = currentPoolNamesSession()
  try {
    const page = await listInstrumentPage(
      { q, page_size: MAX_CANDIDATES, sort: "relevance", prefer_type: preferType },
      controller.signal,
    )
    if (mine !== generation) return
    // Found under a previous sign-in: those are someone else's catalog rows.
    candidates.value = isCurrentPoolNamesSession(origin) ? page.items : []
    candidatesOrigin = origin
  } catch {
    if (mine !== generation) return
    candidates.value = []
  } finally {
    if (mine === generation) {
      searching.value = false
      searched.value = true
    }
  }
  if (mine !== generation) return
  if (confirmFor === mine) {
    confirmFor = null
    confirm()
    if (mine !== generation) return
  }
  await describeTyped(mine)
}

/** The hint under the input for a code typed in full: its name, or why there is none. */
async function describeTyped(mine: number): Promise<void> {
  const exact = exactCandidate.value
  if (exact) {
    hint.value = { kind: "found", code: exact.code, name: exact.name, source: "catalog", origin: candidatesOrigin }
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
  if (!quoteDomainOf(type.value)) {
    hint.value = { kind: "unsupported" }
    return
  }
  const lookupType = type.value
  const origin = currentPoolNamesSession()
  hint.value = { kind: "checking", code }
  const state = await lookupName({ type: lookupType, code })
  if (mine !== generation || typedCode.value !== code || type.value !== lookupType) return
  if (!isCurrentPoolNamesSession(origin)) {
    hint.value = { kind: "idle" }
    return
  }
  if (state?.status === "ok") hint.value = { kind: "found", code, name: state.name, source: "lookup", origin }
  else if (state?.status === "missing") hint.value = { kind: "notfound", code }
  else hint.value = { kind: "failed", code }
}

function reset(): void {
  text.value = ""
  typeTouched.value = false
  open.value = false
  void nextTick(() => input.value?.focus())
}

function pick(item: Instrument): void {
  type.value = item.type
  if (props.tryAdd({ type: item.type, code: item.code, name: item.name || null, origin: candidatesOrigin })) {
    reset()
  } else {
    open.value = false
  }
}

function highlight(index: number): void {
  open.value = true
  activeIndex.value = index
  void nextTick(() => document.getElementById(optionId(index))?.scrollIntoView({ block: "nearest" }))
}

/**
 * Enter / 添加, always against the current query's own results: the highlighted candidate, else the
 * candidate with exactly the typed code, else -- when the text matches a candidate's name -- that
 * candidate is highlighted (a name is not a code), else the code as typed. Pressed while the
 * search is still running, it waits for the results.
 */
function confirm(): void {
  if (!text.value.trim()) return
  if (searching.value) {
    confirmFor = generation
    return
  }
  const active = activeIndex.value >= 0 ? candidates.value[activeIndex.value] : undefined
  if (listVisible.value && active) {
    pick(active)
    return
  }
  if (exactCandidate.value) {
    pick(exactCandidate.value)
    return
  }
  if (nameMatchIndex.value >= 0) {
    highlight(nameMatchIndex.value)
    return
  }
  const code = typedCode.value
  if (!code && candidates.value.length) {
    highlight(0)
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
  const known = current.kind === "found" && current.code === code ? current : null
  const origin = known ? known.origin : currentPoolNamesSession()
  if (props.tryAdd({ type: type.value, code, name: known?.name ?? null, origin })) reset()
}

function move(delta: 1 | -1): void {
  const n = candidates.value.length
  if (!n) return
  highlight(activeIndex.value < 0 ? (delta > 0 ? 0 : n - 1) : (activeIndex.value + delta + n) % n)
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
  } else if (ev.key === "Escape") {
    confirmFor = null // Esc also takes back an Enter still waiting for its search
    if (!listVisible.value) return
    ev.preventDefault()
    ev.stopPropagation()
    open.value = false
    activeIndex.value = -1
  }
}

function clearBlurTimer(): void {
  if (blurTimer) clearTimeout(blurTimer)
  blurTimer = null
}

/** Focus, or a click on the already focused input (e.g. after the list closed on scrolling). */
function onFocus(): void {
  clearBlurTimer()
  if (text.value.trim()) open.value = true
}

function onBlur(): void {
  confirmFor = null // leaving the input (or clicking elsewhere) withdraws a pending Enter
  clearBlurTimer()
  // Delay so a click on an option registers before the list closes; refocused meanwhile: stay open.
  blurTimer = setTimeout(() => {
    blurTimer = null
    if (input.value && document.activeElement === input.value) return
    open.value = false
    activeIndex.value = -1
  }, BLUR_CLOSE_MS)
}

function onTypeChange(ev: Event): void {
  type.value = (ev.target as HTMLSelectElement).value as InstrumentType
  typeTouched.value = true
}

// --- floating list: fixed in <body>, below the input or flipped above it, height = room left.

/** The part of the viewport `el` can show through: the window cut by every clipping ancestor. */
function clipRect(el: HTMLElement): { top: number; bottom: number; left: number; right: number } {
  const clip = { top: 0, bottom: window.innerHeight, left: 0, right: window.innerWidth }
  for (let a = el.parentElement; a && a !== document.body && a !== document.documentElement; a = a.parentElement) {
    const style = getComputedStyle(a)
    if (style.overflowX === "visible" && style.overflowY === "visible") continue
    const r = a.getBoundingClientRect()
    const top = r.top + a.clientTop
    const left = r.left + a.clientLeft
    clip.top = Math.max(clip.top, top)
    clip.left = Math.max(clip.left, left)
    clip.bottom = Math.min(clip.bottom, top + a.clientHeight)
    clip.right = Math.min(clip.right, left + a.clientWidth)
  }
  return clip
}

function close(): void {
  open.value = false
  activeIndex.value = -1
}

function place(): void {
  const el = input.value
  if (!el) return
  const r = el.getBoundingClientRect()
  const clip = clipRect(el)
  const seen =
    Math.min(r.bottom, clip.bottom) > Math.max(r.top, clip.top) &&
    Math.min(r.right, clip.right) > Math.max(r.left, clip.left)
  if (!seen) {
    close() // the input is out of sight (window or a scrolling dialog): no detached list left behind
    return
  }
  const vh = window.innerHeight
  const gap = 4
  const margin = 8
  const below = vh - r.bottom - gap - margin
  const above = r.top - gap - margin
  const down = below >= Math.min(LIST_MAX_HEIGHT, LIST_PREFER_BELOW) || below >= above
  // Never taller than the room actually left on the chosen side.
  const room = Math.min(down ? below : above, LIST_MAX_HEIGHT)
  if (room < LIST_MIN_HEIGHT) {
    close()
    return
  }
  listStyle.value = {
    position: "fixed",
    left: `${Math.round(r.left)}px`,
    width: `${Math.round(r.width)}px`,
    maxHeight: `${Math.floor(room)}px`,
    ...(down ? { top: `${Math.round(r.bottom + gap)}px` } : { bottom: `${Math.round(vh - r.top + gap)}px` }),
  }
}

function onViewportChange(): void {
  if (listVisible.value) place()
}

watch(
  listVisible,
  (visible) => {
    if (visible) {
      place()
      window.addEventListener("scroll", onViewportChange, true)
      window.addEventListener("resize", onViewportChange)
    } else {
      window.removeEventListener("scroll", onViewportChange, true)
      window.removeEventListener("resize", onViewportChange)
    }
  },
  { flush: "post" },
)

onBeforeUnmount(() => {
  generation += 1 // nothing in flight may act any more (search answer, name lookup, pending Enter)
  confirmFor = null
  clearBlurTimer()
  cancelPending()
  window.removeEventListener("scroll", onViewportChange, true)
  window.removeEventListener("resize", onViewportChange)
})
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
      <div class="min-w-0 flex-1 basis-48">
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
          :maxlength="MAX_POOL_CODE_LENGTH"
          autocomplete="off"
          spellcheck="false"
          placeholder="输入代码或名称，回车添加…"
          class="w-full rounded border border-gray-300 px-3 py-2 text-sm"
          @keydown="onKeydown"
          @focus="onFocus"
          @click="onFocus"
          @blur="onBlur"
        />
        <Teleport to="body">
          <ul
            v-show="listVisible"
            :id="listId"
            role="listbox"
            aria-label="标的管理中的匹配标的"
            :style="listStyle"
            class="z-50 overflow-auto rounded border border-gray-200 bg-white py-1 shadow-lg"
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
        </Teleport>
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
      <span v-else-if="hint.kind === 'failed'" class="text-amber-700">暂时查不到名称，仍可添加 {{ hint.code }}</span>
      <span v-else-if="hint.kind === 'unsupported'" class="text-gray-400">该类型无法查询名称，仍可添加</span>
      <span v-else-if="hint.kind === 'invalid'" class="text-red-600">{{ hint.message }}</span>
    </p>
  </div>
</template>
