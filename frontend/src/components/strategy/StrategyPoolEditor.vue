<script setup lang="ts">
import { computed, shallowRef, watch } from "vue"
import { type Group, listGroupInstruments } from "../../api/groups"
import { type Instrument, type InstrumentType, listInstrumentPage } from "../../api/instruments"
import type { PoolEntry, PoolKind } from "../../api/strategies"
import GroupCombobox from "../scheduler/GroupCombobox.vue"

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
  /** The selected preset's default pool, in source order. */
  presetPool: { type: InstrumentType; code: string; name: string }[]
  /** The strategy's current group when it is not the caller's, or deleted: shown read-only. */
  foreignGroup?: { id: number | null; name: string | null; missing: boolean } | null
}>()
const model = defineModel<PoolValue>({ required: true })

const TYPE_LABELS: Record<string, string> = {
  etf: "ETF",
  cn_stock: "A股",
  hk_stock: "港股",
  us_stock: "美股",
  futures: "期货",
  sector: "板块",
}

const importGroupId = shallowRef<number | "">("")
const importing = shallowRef(false)
const notice = shallowRef("")
const query = shallowRef("")
const results = shallowRef<Instrument[]>([])
const manualType = shallowRef<InstrumentType>("etf")
const manualCode = shallowRef("")

const ownGroupSelected = computed(() =>
  model.value.groupId !== null && props.groups.some((g) => g.id === model.value.groupId),
)
/** Copy the preset's default pool into the list (an editable copy; the preset itself is unchanged). */
function importPreset(): void {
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

function addEntry(entry: PoolEntry): void {
  const code = entry.code.trim()
  if (!code) return
  if (codeSet.value.has(code)) {
    notice.value = `${code} 已在列表中`
    return
  }
  notice.value = ""
  update({ codes: [...model.value.codes, { type: entry.type, code }] })
}

function addManual(): void {
  addEntry({ type: manualType.value, code: manualCode.value })
  manualCode.value = ""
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

/** Replace the list with the group's current members, by code — a snapshot that never follows the group. */
async function importGroup(): Promise<void> {
  if (importGroupId.value === "") return
  importing.value = true
  notice.value = ""
  try {
    const members = await listGroupInstruments(importGroupId.value)
    const codes = [...members]
      .sort((a, b) => a.code.localeCompare(b.code))
      .map((m) => ({ type: m.type, code: m.code }))
    update({ codes })
    notice.value = `已导入 ${codes.length} 个标的（快照，之后分组变化不影响列表）`
  } catch {
    notice.value = "导入分组失败"
  } finally {
    importing.value = false
  }
}

// Instrument search for adding entries; the newest query wins.
let searchGeneration = 0
watch(query, async (q) => {
  const generation = ++searchGeneration
  const text = q.trim()
  if (text.length < 2) {
    results.value = []
    return
  }
  try {
    const page = await listInstrumentPage({ q: text, page_size: 8 })
    if (generation === searchGeneration) results.value = page.items
  } catch {
    if (generation === searchGeneration) results.value = []
  }
})

function pick(item: Instrument): void {
  addEntry({ type: item.type, code: item.code })
  query.value = ""
  results.value = []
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
          <span class="w-6 text-xs text-gray-400">{{ i + 1 }}</span>
          <span class="font-mono">{{ entry.code }}</span>
          <span class="text-xs text-gray-500">{{ TYPE_LABELS[entry.type] ?? entry.type }}</span>
          <span class="ml-auto flex gap-1">
            <button type="button" class="rounded px-1.5 text-gray-500 hover:bg-gray-100 disabled:opacity-30" :disabled="i === 0" title="上移" @click="move(i, -1)">↑</button>
            <button type="button" class="rounded px-1.5 text-gray-500 hover:bg-gray-100 disabled:opacity-30" :disabled="i === model.codes.length - 1" title="下移" @click="move(i, 1)">↓</button>
            <button type="button" class="rounded px-1.5 text-red-500 hover:bg-red-50" title="移除" @click="removeAt(i)">✕</button>
          </span>
        </li>
      </ol>
      <p v-else class="text-xs text-gray-400">列表为空：搜索添加或从分组导入。</p>

      <div class="relative">
        <input v-model="query" type="text" placeholder="搜索代码或名称添加…" class="w-full rounded border border-gray-300 px-3 py-2 text-sm" />
        <ul v-if="results.length" class="absolute z-20 mt-1 max-h-56 w-full overflow-auto rounded border border-gray-200 bg-white py-1 shadow-lg">
          <li
            v-for="item in results"
            :key="`${item.type}:${item.code}`"
            class="cursor-pointer px-3 py-1.5 hover:bg-blue-50"
            :class="codeSet.has(item.code) ? 'text-gray-400' : 'text-gray-700'"
            @mousedown.prevent="pick(item)"
          >
            <span class="font-mono">{{ item.code }}</span> {{ item.name }}
            <span class="text-xs text-gray-400">{{ TYPE_LABELS[item.type] ?? item.type }}</span>
          </li>
        </ul>
      </div>
      <div class="flex items-center gap-2">
        <select v-model="manualType" class="rounded border border-gray-300 px-2 py-1.5 text-xs">
          <option v-for="(label, value) in TYPE_LABELS" :key="value" :value="value">{{ label }}</option>
        </select>
        <input v-model="manualCode" type="text" placeholder="或手动输入代码" class="w-40 rounded border border-gray-300 px-2 py-1.5 text-xs" @keydown.enter.prevent="addManual" />
        <button type="button" class="rounded border border-gray-300 px-2 py-1.5 text-xs text-gray-700" @click="addManual">添加</button>
      </div>
    </template>
    <p v-if="notice" class="text-xs text-gray-600">{{ notice }}</p>
  </div>
</template>
