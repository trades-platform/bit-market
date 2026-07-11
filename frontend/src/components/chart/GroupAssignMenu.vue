<script setup lang="ts">
import { computed, ref, watch } from "vue"
import { AxiosError } from "axios"
import {
  listGroups,
  listMemberships,
  createGroup,
  batchAddInstrumentsToGroup,
  removeInstrumentFromGroup,
  type Group,
} from "../../api/groups"
import { listInstrumentPage, type InstrumentType } from "../../api/instruments"
import { useGroupRecentsStore } from "../../stores/groupRecents"

// In-chart "加入分组" control: a popover over the current instrument that lists
// the user's same-type groups, marks the ones it already belongs to, lets the
// user add it (or create a group and add in one step), and orders groups by a
// session most-recently-used signal. All ordering is frontend/session-only.
const props = defineProps<{
  type: InstrumentType
  code: string
  name?: string
}>()

const recents = useGroupRecentsStore()

// Two-way so the host KlineModal can close the popover on Escape before closing
// the whole chart (one Escape peels one layer).
const open = defineModel<boolean>("open", { default: false })
const loaded = ref(false)
const loading = ref(false)
const error = ref("")
const groups = ref<Group[]>([])
// Groups the current instrument already belongs to.
const memberIds = ref<Set<number>>(new Set())
// The resolved instrument id for the charted code, needed to remove it from a
// group. Null when it couldn't be resolved (removal is then disabled).
const instrumentId = ref<number | null>(null)
// Per-group in-flight add state so a row can show a spinner / stay disabled.
const busyIds = ref<Set<number>>(new Set())
const newGroupName = ref("")
const creating = ref(false)

// 持仓 is always pinned first; the rest sort by (session MRU, member, id) so a
// recently used group wins over membership, and a freshly added group (now both
// most-recent and a member) lands right after 持仓.
const ordered = computed<Group[]>(() => {
  const pinned: Group[] = []
  const rest: Group[] = []
  for (const g of groups.value) {
    if (g.name === "持仓") pinned.push(g)
    else rest.push(g)
  }
  rest.sort((a, b) => {
    const ra = recents.rank(a.id)
    const rb = recents.rank(b.id)
    if (ra !== rb) return ra - rb
    const ma = memberIds.value.has(a.id) ? 0 : 1
    const mb = memberIds.value.has(b.id) ? 0 : 1
    if (ma !== mb) return ma - mb
    return a.id - b.id
  })
  return [...pinned, ...rest]
})

function describeError(err: unknown, fallback: string): string {
  const detail =
    err instanceof AxiosError ? err.response?.data?.detail : undefined
  // Use `||` (not `??`) so an empty/blank detail still falls back to a visible
  // message rather than silently rendering the empty-list state.
  return (typeof detail === "string" && detail.trim()) || fallback
}

// Resolve which of this type's groups the current instrument belongs to, plus
// its instrument id (needed for removal). Best-effort: the chart only knows the
// code, so we search instruments of this type for an exact match. On failure we
// degrade gracefully — no ticks, no removal, but adding still works.
async function resolveMembership(): Promise<void> {
  memberIds.value = new Set()
  instrumentId.value = null
  try {
    const page = await listInstrumentPage({ type: props.type, q: props.code, page_size: 100 })
    const match = page.items.find((it) => it.code === props.code)
    if (!match) return
    instrumentId.value = match.id
    const memberships = await listMemberships()
    const ids = new Set<number>()
    for (const [gid, instrumentIds] of Object.entries(memberships)) {
      if (instrumentIds.includes(match.id)) ids.add(Number(gid))
    }
    memberIds.value = ids
  } catch {
    // Membership resolution is best-effort; leave ticks empty on failure.
  }
}

// Lazy-load groups + membership on first open.
async function load(): Promise<void> {
  loading.value = true
  error.value = ""
  try {
    groups.value = await listGroups(props.type)
    await resolveMembership()
    loaded.value = true
  } catch (err) {
    error.value = describeError(err, "加载分组失败")
  } finally {
    loading.value = false
  }
}

function toggle(): void {
  open.value = !open.value
}

// Load on open (once), and clear any stale error on close. A watcher — rather
// than gating inside toggle() — guarantees the fetch runs whenever the popover
// becomes visible, including when the host opens it, and is immune to any
// read-after-write timing of the v-model-backed `open`.
watch(open, (isOpen) => {
  if (!isOpen) {
    error.value = ""
    return
  }
  if (!loaded.value && !loading.value) void load()
})

// The menu instance is reused as the chart navigates between symbols (no
// per-code remount), so drop stale membership/id when the code changes and
// re-resolve if the popover is currently open.
watch(
  () => props.code,
  () => {
    memberIds.value = new Set()
    instrumentId.value = null
    if (open.value && loaded.value) void resolveMembership()
  },
)

async function addTo(group: Group): Promise<void> {
  if (busyIds.value.has(group.id) || memberIds.value.has(group.id)) return
  busyIds.value = new Set(busyIds.value).add(group.id)
  error.value = ""
  try {
    await batchAddInstrumentsToGroup(group.id, {
      instrument_type: props.type,
      items: [{ code: props.code, name: props.name }],
    })
    memberIds.value = new Set(memberIds.value).add(group.id)
    recents.noteUsed(group.id)
  } catch (err) {
    error.value = describeError(err, "加入分组失败")
  } finally {
    const next = new Set(busyIds.value)
    next.delete(group.id)
    busyIds.value = next
  }
}

async function createAndAdd(): Promise<void> {
  const trimmed = newGroupName.value.trim()
  if (!trimmed || creating.value) return
  creating.value = true
  error.value = ""
  try {
    const created = await createGroup(trimmed, props.type)
    groups.value = [...groups.value, created]
    newGroupName.value = ""
    await addTo(created)
  } catch (err) {
    error.value = describeError(err, "创建分组失败")
  } finally {
    creating.value = false
  }
}

async function removeFrom(group: Group): Promise<void> {
  if (instrumentId.value == null) return
  if (busyIds.value.has(group.id) || !memberIds.value.has(group.id)) return
  busyIds.value = new Set(busyIds.value).add(group.id)
  error.value = ""
  try {
    await removeInstrumentFromGroup(group.id, instrumentId.value)
    const next = new Set(memberIds.value)
    next.delete(group.id)
    memberIds.value = next
    recents.noteUsed(group.id)
  } catch (err) {
    error.value = describeError(err, "移出分组失败")
  } finally {
    const next = new Set(busyIds.value)
    next.delete(group.id)
    busyIds.value = next
  }
}

// Whole-row click: add when not a member, remove when it is (and removable).
function onRowClick(group: Group): void {
  if (busyIds.value.has(group.id)) return
  if (memberIds.value.has(group.id)) {
    if (instrumentId.value != null) void removeFrom(group)
    return
  }
  void addTo(group)
}
</script>

<template>
  <div class="relative">
    <button
      type="button"
      class="flex h-9 items-center gap-1.5 rounded border border-gray-200 px-3 text-sm font-medium text-gray-600 hover:bg-gray-50"
      :class="open ? 'bg-gray-100' : ''"
      title="加入分组"
      aria-label="加入分组"
      @click="toggle"
    >
      <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="h-4 w-4">
        <path stroke-linecap="round" stroke-linejoin="round" d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
        <path stroke-linecap="round" stroke-linejoin="round" d="M12 11v4M10 13h4" />
      </svg>
      <span class="hidden md:inline">分组</span>
    </button>

    <!-- Click-away backdrop + popover -->
    <template v-if="open">
      <div class="fixed inset-0 z-40" @click="open = false" />
      <div
        class="absolute right-0 top-full z-50 mt-1 w-64 rounded-lg border border-gray-200 bg-white p-2 shadow-lg"
      >
        <p class="px-1.5 pb-1.5 text-xs font-medium text-gray-500">管理分组</p>

        <p v-if="loading" class="px-1.5 py-3 text-center text-xs text-gray-400">加载中…</p>
        <p v-else-if="error" class="px-1.5 py-2 text-xs text-red-500">{{ error }}</p>

        <div v-else class="max-h-64 overflow-y-auto">
          <p v-if="ordered.length === 0" class="px-1.5 py-2 text-xs text-gray-400">
            暂无分组，可在下方新建。
          </p>
          <div
            v-for="g in ordered"
            :key="g.id"
            class="group/row flex w-full items-center justify-between gap-2 rounded px-1.5 py-1.5 text-left text-sm hover:bg-gray-50"
            :class="busyIds.has(g.id) ? 'cursor-default' : 'cursor-pointer'"
            @click="onRowClick(g)"
          >
            <span class="min-w-0 truncate text-gray-700">{{ g.name }}</span>
            <span v-if="busyIds.has(g.id)" class="shrink-0 text-xs text-gray-400">…</span>
            <template v-else-if="memberIds.has(g.id)">
              <!-- Member: show 已加入, swap to 移除 on hover when removable. -->
              <span
                v-if="instrumentId == null"
                class="shrink-0 text-xs font-medium text-green-600"
                title="已在此分组"
              >✓ 已加入</span>
              <span v-else class="shrink-0 text-xs font-medium" title="点击移出该分组">
                <span class="text-green-600 group-hover/row:hidden">✓ 已加入</span>
                <span class="hidden text-red-600 group-hover/row:inline">✕ 移除</span>
              </span>
            </template>
            <span v-else class="shrink-0 text-xs text-blue-600">加入</span>
          </div>
        </div>

        <!-- Inline create-and-add -->
        <div class="mt-1.5 flex items-center gap-1.5 border-t border-gray-100 pt-1.5">
          <input
            v-model="newGroupName"
            type="text"
            placeholder="新建分组…"
            class="min-w-0 flex-1 rounded border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500"
            @keyup.enter="createAndAdd"
          />
          <button
            type="button"
            class="shrink-0 rounded bg-blue-600 px-2.5 py-1 text-xs font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-gray-300"
            :disabled="!newGroupName.trim() || creating"
            @click="createAndAdd"
          >新建</button>
        </div>
      </div>
    </template>
  </div>
</template>
