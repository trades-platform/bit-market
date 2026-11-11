<script setup lang="ts">
import { computed, onBeforeUnmount, shallowRef, watch } from "vue"
import { type Group, listGroupInstruments } from "../../api/groups"
import type { InstrumentType } from "../../api/instruments"
import type { PoolEntry, PoolKind } from "../../api/strategies"
import {
  currentPoolNamesSession,
  isCurrentPoolNamesSession,
  poolNameState,
  poolNamesSession,
  rememberName,
  usePoolNames,
} from "../../composables/usePoolNames"
import { MAX_POOL_CODE_LENGTH, INSTRUMENT_TYPE_LABELS as TYPE_LABELS } from "../../utils/instrumentCode"
import GroupCombobox from "../scheduler/GroupCombobox.vue"
import PoolCodeCombobox, { type PoolCandidate } from "./PoolCodeCombobox.vue"

export interface PoolValue {
  kind: PoolKind
  groupId: number | null
  codes: PoolEntry[]
}

// Edits a strategy's pool: the preset's default pool, a live group, or an ordered list (optionally a
// snapshot of a group or of the preset pool).
const props = defineProps<{
  /** The caller's own groups (the only ones that can be chosen). */
  groups: Group[]
  /** The selected preset's default pool, in source order, named for the signed-in user (meta). */
  presetPool: { type: InstrumentType; code: string; name: string }[]
  /** The strategy's current group when it is not the caller's, or deleted: shown read-only. */
  foreignGroup?: { id: number | null; name: string | null; missing: boolean } | null
}>()
const model = defineModel<PoolValue>({ required: true })

const importGroupId = shallowRef<number | "">("")
const importing = shallowRef(false)
const notice = shallowRef("")
const { resolveNames } = usePoolNames({ share: true })

// Names are display only (pool_codes stays {type, code}). An imported preset pool or group shows the
// names it came with at once; any other entry without a known name — e.g. a saved list being
// edited — is looked up (per user) in one batch. The preset pool's names only ever name what was
// imported from it, as a fallback that never replaces a name the lookup gave.
watch(
  // A new sign-in session starts with an empty cache: look the names up again.
  () => [model.value.kind, model.value.codes, poolNamesSession()] as const,
  ([kind, codes]) => {
    if (kind === "list" && codes.length) void resolveNames(codes)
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

const ownGroupSelected = computed(() =>
  model.value.groupId !== null && props.groups.some((g) => g.id === model.value.groupId),
)
/** Copy the preset's default pool into the list (an editable copy; the preset itself is unchanged). */
function importPreset(): void {
  const origin = currentPoolNamesSession()
  for (const m of props.presetPool) rememberName(origin, m.type, m.code, m.name, { weak: true })
  update({ kind: "list", codes: props.presetPool.map((m) => ({ type: m.type, code: m.code })) })
  notice.value = `已导入预设池 ${props.presetPool.length} 个标的（副本，可调整顺序与成员）`
}

/** The stored group is foreign or deleted and still selected: read-only until replaced. */
const showForeign = computed(
  () => !!props.foreignGroup && model.value.kind === "group" && !ownGroupSelected.value,
)
const comboValue = computed<number | "">(() => (ownGroupSelected.value ? (model.value.groupId as number) : ""))
const codeSet = computed(() => new Set(model.value.codes.map((e) => e.code)))

function update(patch: Partial<PoolValue>): void {
  model.value = { ...model.value, ...patch }
}

function setKind(kind: PoolKind): void {
  update({ kind })
}

function setGroup(id: number | ""): void {
  update({ groupId: id === "" ? null : id })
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
  update({ codes: [...model.value.codes, { type: entry.type, code }] })
  return true
}

function removeAt(i: number): void {
  const codes = [...model.value.codes]
  codes.splice(i, 1)
  update({ codes })
}

function move(i: number, delta: -1 | 1): void {
  const j = i + delta
  const codes = [...model.value.codes]
  if (j < 0 || j >= codes.length) return
  ;[codes[i], codes[j]] = [codes[j], codes[i]]
  update({ codes })
}

/** The import in flight; aborted when the editor closes, so a late answer changes nothing. */
let importController: AbortController | null = null

onBeforeUnmount(() => {
  importController?.abort()
  importController = null
})

/** Replace the list with the group's current members, by code — a snapshot that never follows the group. */
async function importGroup(): Promise<void> {
  if (importGroupId.value === "") return
  importController?.abort()
  const controller = new AbortController()
  importController = controller
  const origin = currentPoolNamesSession()
  // Superseded, closed, or signed out meanwhile: drop the answer (names and list alike).
  const stale = () => importController !== controller || !isCurrentPoolNamesSession(origin)
  importing.value = true
  notice.value = ""
  try {
    const members = await listGroupInstruments(importGroupId.value, controller.signal)
    if (stale()) return
    for (const m of members) rememberName(origin, m.type, m.code, m.name)
    const codes = [...members]
      .sort((a, b) => a.code.localeCompare(b.code))
      .map((m) => ({ type: m.type, code: m.code }))
    update({ codes })
    notice.value = `已导入 ${codes.length} 个标的（快照，之后分组变化不影响列表）`
  } catch {
    if (!stale()) notice.value = "导入分组失败"
  } finally {
    if (importController === controller) {
      importController = null
      importing.value = false
    }
  }
}
</script>

<template>
  <div class="space-y-3 text-sm">
    <div class="flex flex-wrap gap-4">
      <label class="flex items-center gap-1">
        <input type="radio" :checked="model.kind === 'preset'" @change="setKind('preset')" />
        使用预设默认池
      </label>
      <label class="flex items-center gap-1">
        <input type="radio" :checked="model.kind === 'group'" @change="setKind('group')" />
        分组（跟随分组成员变化）
      </label>
      <label class="flex items-center gap-1">
        <input type="radio" :checked="model.kind === 'list'" @change="setKind('list')" />
        列表（固定顺序）
      </label>
    </div>

    <template v-if="model.kind === 'preset'">
      <ol class="divide-y divide-gray-100 rounded border border-gray-200">
        <li v-for="(m, i) in presetPool" :key="m.code" class="flex items-center gap-2 px-3 py-1.5">
          <span class="w-6 text-xs text-gray-400">{{ i + 1 }}</span>
          <span class="font-mono">{{ m.code }}</span>
          <span class="text-xs text-gray-500">{{ m.name }}</span>
        </li>
      </ol>
      <div class="flex items-center gap-2">
        <button type="button" class="rounded border border-gray-300 px-3 py-1.5 text-xs text-gray-700" @click="importPreset">
          导入预设池到列表（编辑副本）
        </button>
        <span class="text-xs text-gray-500">顺序即同分时的优先顺序；更换预设会随之更换标的池（并重新回放）。</span>
      </div>
    </template>

    <template v-else-if="model.kind === 'group'">
      <div v-if="showForeign" class="rounded border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
        当前分组：{{ foreignGroup?.name ?? `#${foreignGroup?.id ?? "?"}` }}
        <strong>{{ foreignGroup?.missing ? "（分组已删除）" : "（非本人分组）" }}</strong>
        — 只读；如需修改标的池，请选择本人的分组或改用列表。
      </div>
      <GroupCombobox :groups="groups" :model-value="comboValue" placeholder="选择本人分组…" @update:model-value="setGroup" />
      <p class="text-xs text-gray-500">
        每次运行按分组当前成员（按代码排序）续算；成员变化不清空模拟账户，移出但仍持有的标的按规则卖出，新成员数据足够后参与排名。
      </p>
    </template>

    <template v-else>
      <div class="flex flex-wrap items-center gap-2">
        <button type="button" class="rounded border border-gray-300 px-3 py-1.5 text-xs text-gray-700" @click="importPreset">
          导入预设池
        </button>
        <div class="w-56">
          <GroupCombobox v-model="importGroupId" :groups="groups" placeholder="从分组导入…" />
        </div>
        <button
          type="button"
          class="rounded border border-gray-300 px-3 py-1.5 text-xs text-gray-700 disabled:opacity-50"
          :disabled="importGroupId === '' || importing"
          @click="importGroup"
        >
          {{ importing ? "导入中…" : "导入快照（替换列表）" }}
        </button>
      </div>

      <ol v-if="model.codes.length" class="divide-y divide-gray-100 rounded border border-gray-200">
        <li v-for="(entry, i) in model.codes" :key="entry.code" class="flex items-center gap-2 px-3 py-1.5">
          <span class="w-6 shrink-0 text-xs text-gray-400">{{ i + 1 }}</span>
          <!-- w-0: a long name must not widen the form's min-content width; on a narrow screen the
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
            <button type="button" class="rounded px-1.5 text-gray-500 hover:bg-gray-100 disabled:opacity-30" :disabled="i === model.codes.length - 1" title="下移" @click="move(i, 1)">↓</button>
            <button type="button" class="rounded px-1.5 text-red-500 hover:bg-red-50" title="移除" @click="removeAt(i)">✕</button>
          </span>
        </li>
      </ol>
      <p v-else class="text-xs text-gray-400">列表为空：输入代码或名称添加，或导入预设池/分组。</p>

      <PoolCodeCombobox :existing="codeSet" :try-add="addEntry" />
    </template>
    <p v-if="notice" class="text-xs text-gray-600">{{ notice }}</p>
  </div>
</template>
