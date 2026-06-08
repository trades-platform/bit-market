<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import { AxiosError } from "axios"
import {
  type Instrument,
  createInstrument,
  deleteInstrument,
  listInstruments,
  updateInstrument,
} from "../api/instruments"
import {
  type Group,
  addInstrumentToGroup,
  createGroup,
  deleteGroup,
  listGroups,
  listGroupInstruments,
  removeInstrumentFromGroup,
} from "../api/groups"

const etfs = ref<Instrument[]>([])
const groups = ref<Group[]>([])
// instrument id -> set of group ids it belongs to
const membership = ref<Map<number, Set<number>>>(new Map())
const loading = ref(false)
const error = ref("")

const newCode = ref("")
const newName = ref("")
const creating = ref(false)

const editingId = ref<number | null>(null)
const editName = ref("")
const savingEdit = ref(false)

const newGroupName = ref("")
const creatingGroup = ref(false)

// List filters
const searchQuery = ref("")
const groupFilter = ref("all") // "all" | "none" | String(groupId)

const filteredEtfs = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  const gf = groupFilter.value
  return etfs.value.filter((etf) => {
    const matchesText =
      !q || etf.code.toLowerCase().includes(q) || etf.name.toLowerCase().includes(q)
    if (!matchesText) return false
    if (gf === "all") return true
    const ids = membership.value.get(etf.id)
    if (gf === "none") return !ids || ids.size === 0
    return ids?.has(Number(gf)) ?? false
  })
})

const isFiltering = computed(() => searchQuery.value.trim() !== "" || groupFilter.value !== "all")

function clearFilters() {
  searchQuery.value = ""
  groupFilter.value = "all"
}

function describeError(err: unknown, fallback: string): string {
  if (err instanceof AxiosError) {
    if (err.response?.status === 409) return "已存在同名记录。"
    const detail = err.response?.data?.detail
    if (typeof detail === "string") return detail
  }
  return fallback
}

const groupById = computed(() => {
  const map = new Map<number, Group>()
  for (const g of groups.value) map.set(g.id, g)
  return map
})

function groupsOf(instrumentId: number): Group[] {
  const ids = membership.value.get(instrumentId)
  if (!ids) return []
  return [...ids].map((id) => groupById.value.get(id)).filter((g): g is Group => !!g)
}

function availableGroupsFor(instrumentId: number): Group[] {
  const ids = membership.value.get(instrumentId) ?? new Set<number>()
  return groups.value.filter((g) => !ids.has(g.id))
}

async function loadAll() {
  loading.value = true
  error.value = ""
  try {
    const [etfList, groupList] = await Promise.all([listInstruments("etf"), listGroups("etf")])
    etfs.value = etfList
    groups.value = groupList

    const map = new Map<number, Set<number>>()
    const memberLists = await Promise.all(
      groupList.map((g) => listGroupInstruments(g.id).then((items) => ({ group: g, items }))),
    )
    for (const { group, items } of memberLists) {
      for (const item of items) {
        if (!map.has(item.id)) map.set(item.id, new Set())
        map.get(item.id)!.add(group.id)
      }
    }
    membership.value = map

    // Reset the group filter if the selected group no longer exists.
    if (
      groupFilter.value !== "all" &&
      groupFilter.value !== "none" &&
      !groupList.some((g) => String(g.id) === groupFilter.value)
    ) {
      groupFilter.value = "all"
    }
  } catch (err) {
    error.value = describeError(err, "加载数据失败。")
  } finally {
    loading.value = false
  }
}

async function handleCreate() {
  const code = newCode.value.trim()
  const name = newName.value.trim()
  if (!code || !name) {
    error.value = "请填写代码和名称。"
    return
  }
  creating.value = true
  error.value = ""
  try {
    await createInstrument({ type: "etf", code, name })
    newCode.value = ""
    newName.value = ""
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "创建 ETF 失败。")
  } finally {
    creating.value = false
  }
}

function startEdit(etf: Instrument) {
  editingId.value = etf.id
  editName.value = etf.name
  error.value = ""
}

function cancelEdit() {
  editingId.value = null
  editName.value = ""
}

async function saveEdit(etf: Instrument) {
  const name = editName.value.trim()
  if (!name) {
    error.value = "名称不能为空。"
    return
  }
  savingEdit.value = true
  error.value = ""
  try {
    await updateInstrument(etf.id, { name })
    cancelEdit()
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "更新 ETF 失败。")
  } finally {
    savingEdit.value = false
  }
}

async function handleDelete(etf: Instrument) {
  if (!window.confirm(`确定要删除 ETF “${etf.name}”（${etf.code}）吗？`)) return
  error.value = ""
  try {
    await deleteInstrument(etf.id)
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "删除 ETF 失败。")
  }
}

async function handleCreateGroup() {
  const name = newGroupName.value.trim()
  if (!name) {
    error.value = "请输入分组名称。"
    return
  }
  creatingGroup.value = true
  error.value = ""
  try {
    await createGroup(name, "etf")
    newGroupName.value = ""
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "创建分组失败。")
  } finally {
    creatingGroup.value = false
  }
}

async function handleDeleteGroup(group: Group) {
  if (!window.confirm(`确定要删除分组“${group.name}”吗？该分组下的 ETF 不会被删除。`)) return
  error.value = ""
  try {
    await deleteGroup(group.id)
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "删除分组失败。")
  }
}

async function handleAssign(etf: Instrument, event: Event) {
  const select = event.target as HTMLSelectElement
  const groupId = Number(select.value)
  if (!groupId) return
  error.value = ""
  try {
    await addInstrumentToGroup(groupId, etf.id)
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "添加到分组失败。")
  }
}

async function handleUnassign(etf: Instrument, group: Group) {
  error.value = ""
  try {
    await removeInstrumentFromGroup(group.id, etf.id)
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "移出分组失败。")
  }
}

onMounted(loadAll)
</script>

<template>
  <div class="space-y-6">
    <!-- Top row: Add ETF + Group management -->
    <div class="grid gap-4 lg:grid-cols-2">
      <!-- Add ETF card -->
      <section class="rounded-lg border border-gray-200 bg-white p-4">
        <h3 class="text-sm font-semibold text-gray-700">添加 ETF</h3>
        <p class="mt-1 text-xs text-gray-500">录入你要跟踪的 ETF 代码与名称。</p>
        <form class="mt-4 space-y-3" @submit.prevent="handleCreate">
          <div class="grid gap-3 sm:grid-cols-2">
            <div class="flex flex-col">
              <label class="mb-1 text-xs font-medium text-gray-600" for="etf-code">代码</label>
              <input
                id="etf-code"
                v-model="newCode"
                type="text"
                placeholder="如 510300"
                class="w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
              />
            </div>
            <div class="flex flex-col">
              <label class="mb-1 text-xs font-medium text-gray-600" for="etf-name">名称</label>
              <input
                id="etf-name"
                v-model="newName"
                type="text"
                placeholder="如 沪深300ETF"
                class="w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
              />
            </div>
          </div>
          <button
            type="submit"
            :disabled="creating"
            class="w-full rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-blue-700 disabled:opacity-50 sm:w-auto"
          >
            {{ creating ? "添加中..." : "添加 ETF" }}
          </button>
        </form>
      </section>

      <!-- Group management card -->
      <section class="rounded-lg border border-gray-200 bg-white p-4">
        <h3 class="text-sm font-semibold text-gray-700">分组管理</h3>
        <p class="mt-1 text-xs text-gray-500">把 ETF 归入不同分组，一个 ETF 可同时属于多个分组。</p>
        <div class="mt-4 flex gap-2">
          <input
            id="group-name"
            v-model="newGroupName"
            type="text"
            placeholder="新建分组，如 持仓、科技"
            class="min-w-0 flex-1 rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
            @keyup.enter="handleCreateGroup"
          />
          <button
            type="button"
            :disabled="creatingGroup"
            class="shrink-0 rounded-md bg-gray-800 px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-gray-900 disabled:opacity-50"
            @click="handleCreateGroup"
          >
            {{ creatingGroup ? "创建中..." : "新建" }}
          </button>
        </div>
        <div class="mt-3 flex flex-wrap gap-2">
          <span v-if="groups.length === 0" class="text-sm text-gray-400">还没有分组。</span>
          <span
            v-for="group in groups"
            :key="group.id"
            class="inline-flex items-center gap-1 rounded-full bg-gray-100 px-3 py-1 text-sm text-gray-700"
          >
            {{ group.name }}
            <button
              type="button"
              class="text-gray-400 hover:text-red-600"
              :title="`删除分组 ${group.name}`"
              @click="handleDeleteGroup(group)"
            >
              ×
            </button>
          </span>
        </div>
      </section>
    </div>

    <!-- Error banner -->
    <p v-if="error" class="rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ error }}
    </p>

    <!-- ETF list -->
    <section class="rounded-lg border border-gray-200 bg-white">
      <header class="flex items-center justify-between border-b border-gray-100 px-4 py-3">
        <h3 class="flex items-center gap-2 text-sm font-semibold text-gray-700">
          ETF 列表
          <span class="rounded-full bg-gray-100 px-2 py-0.5 text-xs font-medium text-gray-500">
            {{ isFiltering ? `${filteredEtfs.length} / ${etfs.length}` : etfs.length }}
          </span>
        </h3>
        <button
          type="button"
          :disabled="loading"
          class="rounded-md p-1.5 text-gray-400 transition-colors hover:bg-gray-100 hover:text-gray-600 disabled:opacity-50"
          title="刷新"
          @click="loadAll"
        >
          <svg
            class="h-4 w-4"
            :class="loading ? 'animate-spin' : ''"
            fill="none"
            viewBox="0 0 24 24"
            stroke="currentColor"
            stroke-width="2"
          >
            <path stroke-linecap="round" stroke-linejoin="round" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
          </svg>
        </button>
      </header>

      <!-- Filter bar -->
      <div class="flex flex-wrap items-center gap-2 border-b border-gray-100 px-4 py-2.5">
        <div class="relative min-w-0 flex-1">
          <svg class="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-gray-400" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M21 21l-4.35-4.35M11 19a8 8 0 100-16 8 8 0 000 16z" />
          </svg>
          <input
            v-model="searchQuery"
            type="text"
            placeholder="搜索代码或名称"
            class="w-full rounded-md border border-gray-300 py-1.5 pl-8 pr-3 text-sm focus:border-blue-500 focus:outline-none"
          />
        </div>
        <select
          v-model="groupFilter"
          class="shrink-0 rounded-md border border-gray-300 px-2 py-1.5 text-sm text-gray-700 focus:border-blue-500 focus:outline-none"
        >
          <option value="all">全部分组</option>
          <option value="none">未分组</option>
          <option v-for="group in groups" :key="group.id" :value="String(group.id)">
            {{ group.name }}
          </option>
        </select>
        <button
          v-if="isFiltering"
          type="button"
          class="shrink-0 text-sm text-gray-500 hover:text-gray-700"
          @click="clearFilters"
        >
          清除
        </button>
      </div>

      <div class="overflow-x-auto">
        <table class="w-full min-w-[640px] text-left text-sm">
          <thead class="bg-gray-50 text-xs uppercase text-gray-500">
            <tr>
              <th class="px-4 py-3 font-medium">代码</th>
              <th class="px-4 py-3 font-medium">名称</th>
              <th class="px-4 py-3 font-medium">分组</th>
              <th class="px-4 py-3 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-gray-100">
            <tr v-if="loading">
              <td colspan="4" class="px-4 py-10 text-center text-gray-400">加载中...</td>
            </tr>
            <tr v-else-if="etfs.length === 0">
              <td colspan="4" class="px-4 py-10 text-center text-gray-400">还没有 ETF，先在上方添加一个吧。</td>
            </tr>
            <tr v-else-if="filteredEtfs.length === 0">
              <td colspan="4" class="px-4 py-10 text-center text-gray-400">没有符合筛选条件的 ETF。</td>
            </tr>
            <tr v-for="etf in filteredEtfs" v-else :key="etf.id" class="hover:bg-gray-50">
              <td class="px-4 py-3 font-mono text-gray-700">{{ etf.code }}</td>
              <td class="px-4 py-3 text-gray-900">
                <input
                  v-if="editingId === etf.id"
                  v-model="editName"
                  type="text"
                  class="w-full rounded-md border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:outline-none"
                  @keyup.enter="saveEdit(etf)"
                />
                <span v-else>{{ etf.name }}</span>
              </td>
              <td class="px-4 py-3">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span
                    v-for="group in groupsOf(etf.id)"
                    :key="group.id"
                    class="inline-flex items-center gap-1 rounded-full bg-blue-50 px-2 py-0.5 text-xs text-blue-700"
                  >
                    {{ group.name }}
                    <button
                      type="button"
                      class="text-blue-400 hover:text-red-600"
                      :title="`移出分组 ${group.name}`"
                      @click="handleUnassign(etf, group)"
                    >
                      ×
                    </button>
                  </span>
                  <select
                    v-if="availableGroupsFor(etf.id).length > 0"
                    :key="'add-' + etf.id + '-' + groupsOf(etf.id).map((g) => g.id).join('-')"
                    class="rounded-md border border-dashed border-gray-300 bg-white px-2 py-0.5 text-xs text-gray-500 focus:border-blue-500 focus:outline-none"
                    @change="handleAssign(etf, $event)"
                  >
                    <option value="">+ 添加分组</option>
                    <option v-for="group in availableGroupsFor(etf.id)" :key="group.id" :value="group.id">
                      {{ group.name }}
                    </option>
                  </select>
                  <span v-else-if="groupsOf(etf.id).length === 0" class="text-xs text-gray-300">—</span>
                </div>
              </td>
              <td class="px-4 py-3 text-right whitespace-nowrap">
                <template v-if="editingId === etf.id">
                  <button
                    :disabled="savingEdit"
                    class="mr-2 text-sm font-medium text-blue-600 hover:text-blue-800 disabled:opacity-50"
                    @click="saveEdit(etf)"
                  >
                    保存
                  </button>
                  <button class="text-sm text-gray-500 hover:text-gray-700" @click="cancelEdit">
                    取消
                  </button>
                </template>
                <template v-else>
                  <button
                    class="mr-2 text-sm font-medium text-blue-600 hover:text-blue-800"
                    @click="startEdit(etf)"
                  >
                    编辑
                  </button>
                  <button class="text-sm font-medium text-red-600 hover:text-red-800" @click="handleDelete(etf)">
                    删除
                  </button>
                </template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>
