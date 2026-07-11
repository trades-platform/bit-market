<script setup lang="ts">
import { computed, ref, watch } from "vue"
import { AxiosError } from "axios"
import {
  batchAddInstrumentsToGroup,
  createGroup,
  listGroups,
  type Group,
  type GroupBatchAssignResponse,
} from "../../api/groups"
import type { InstrumentType } from "../../api/instruments"

/**
 * Batch "加入分组" control for a screening results table: a trigger button plus
 * the choose/create-group dialog, a confirm step, and a result summary banner.
 * The parent owns row selection (checkbox column) and feeds the checked rows in
 * via ``selected``; on success this emits ``assigned`` so the parent can clear
 * its selection. Self-contained so every screening view reuses one component.
 */
const props = defineProps<{
  type: InstrumentType
  selected: { code: string; name?: string }[]
}>()

const emit = defineEmits<{ assigned: [] }>()

const TYPE_LABELS: Record<InstrumentType, string> = {
  etf: "ETF",
  cn_stock: "A 股",
  hk_stock: "港股",
  us_stock: "美股",
  futures: "期货",
  sector: "板块",
}
const typeLabel = computed(() => TYPE_LABELS[props.type] ?? "标的")

const groups = ref<Group[]>([])
const groupLoadError = ref("")
const selectedGroupId = ref<number | null>(null)
const newGroupName = ref("")
const creatingGroup = ref(false)

const dialogOpen = ref(false)
const confirmOpen = ref(false)
const loading = ref(false)
const error = ref("")
const result = ref<GroupBatchAssignResponse | null>(null)

const selectedListExpanded = ref(false)
const confirmListExpanded = ref(false)
const failedListExpanded = ref(false)
const previewItemLimit = ref(20)

function updatePreviewItemLimit(): void {
  previewItemLimit.value = window.innerWidth < 640 ? 8 : 20
}

const selectedGroup = computed(
  () => groups.value.find((group) => group.id === selectedGroupId.value) ?? null,
)
const failedItems = computed(
  () => result.value?.items.filter((item) => item.status === "failed") ?? [],
)
const hasSelectedOverflow = computed(() => props.selected.length > previewItemLimit.value)
const selectedPreview = computed(() =>
  selectedListExpanded.value || !hasSelectedOverflow.value
    ? props.selected
    : props.selected.slice(0, previewItemLimit.value),
)
const confirmPreview = computed(() =>
  confirmListExpanded.value || !hasSelectedOverflow.value
    ? props.selected
    : props.selected.slice(0, previewItemLimit.value),
)
const hasFailedOverflow = computed(() => failedItems.value.length > previewItemLimit.value)
const failedPreview = computed(() =>
  failedListExpanded.value || !hasFailedOverflow.value
    ? failedItems.value
    : failedItems.value.slice(0, previewItemLimit.value),
)

async function loadGroups(): Promise<void> {
  groupLoadError.value = ""
  try {
    const list = await listGroups(props.type)
    groups.value = list
    if (selectedGroupId.value === null || !list.some((g) => g.id === selectedGroupId.value)) {
      selectedGroupId.value = list[0]?.id ?? null
    }
  } catch {
    groupLoadError.value = "加载分组失败"
    groups.value = []
    selectedGroupId.value = null
  }
}

// Reload groups whenever the view's instrument type changes (e.g. A股 → 港股).
watch(() => props.type, () => void loadGroups(), { immediate: true })

function openDialog(): void {
  if (props.selected.length === 0) return
  updatePreviewItemLimit()
  error.value = ""
  confirmOpen.value = false
  selectedListExpanded.value = false
  confirmListExpanded.value = false
  result.value = null
  void loadGroups()
  dialogOpen.value = true
}

function closeDialog(): void {
  dialogOpen.value = false
  confirmOpen.value = false
  error.value = ""
  selectedListExpanded.value = false
  confirmListExpanded.value = false
}

function openConfirm(): void {
  if (!selectedGroup.value || props.selected.length === 0) {
    error.value = "请选择分组并至少勾选一条标的。"
    return
  }
  error.value = ""
  confirmListExpanded.value = false
  confirmOpen.value = true
}

function closeConfirm(): void {
  confirmOpen.value = false
  confirmListExpanded.value = false
}

async function handleCreateGroup(): Promise<void> {
  const name = newGroupName.value.trim()
  if (!name) {
    error.value = "请输入分组名称。"
    return
  }
  creatingGroup.value = true
  error.value = ""
  try {
    const created = await createGroup(name, props.type)
    groups.value = [...groups.value, created]
    selectedGroupId.value = created.id
    newGroupName.value = ""
  } catch (err) {
    error.value =
      err instanceof AxiosError ? (err.response?.data?.detail ?? "创建分组失败") : "创建分组失败"
  } finally {
    creatingGroup.value = false
  }
}

async function submit(): Promise<void> {
  if (!selectedGroup.value || props.selected.length === 0) return
  loading.value = true
  error.value = ""
  try {
    result.value = await batchAddInstrumentsToGroup(selectedGroup.value.id, {
      instrument_type: props.type,
      items: props.selected.map((item) => ({ code: item.code, name: item.name })),
    })
    confirmOpen.value = false
    dialogOpen.value = false
    selectedListExpanded.value = false
    confirmListExpanded.value = false
    failedListExpanded.value = false
    emit("assigned")
  } catch (err) {
    error.value =
      err instanceof AxiosError
        ? (err.response?.data?.detail ?? "批量加入分组失败")
        : "批量加入分组失败"
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div class="contents">
    <button
      type="button"
      class="rounded border border-emerald-600 px-3 py-2 text-sm font-medium text-emerald-700 enabled:hover:bg-emerald-50 disabled:opacity-40"
      :disabled="selected.length === 0"
      @click="openDialog"
    >
      批量入组（{{ selected.length }}）
    </button>

    <p v-if="groupLoadError" class="basis-full rounded bg-amber-50 px-3 py-2 text-sm text-amber-700">
      {{ groupLoadError }}
    </p>

    <!-- Result summary -->
    <section
      v-if="result"
      class="basis-full rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800"
    >
      <div class="flex flex-wrap items-center gap-2">
        <strong>批量入组完成</strong>
        <span>目标分组：{{ result.group.name }}</span>
        <span>总计 {{ result.summary.total }} 条</span>
        <span>新增并加入 {{ result.summary.created_linked }} 条</span>
        <span>已加入 {{ result.summary.linked }} 条</span>
        <span>已存在 {{ result.summary.already_linked }} 条</span>
        <span v-if="result.summary.failed">失败 {{ result.summary.failed }} 条</span>
        <button
          type="button"
          class="ml-auto rounded p-1 text-emerald-600 hover:bg-emerald-100"
          title="关闭"
          @click="result = null"
        >
          <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
          </svg>
        </button>
      </div>
      <div v-if="failedItems.length" class="mt-2 text-xs text-emerald-700">
        失败项：
        <span
          v-for="item in failedPreview"
          :key="item.code"
          class="mr-2 inline-block rounded bg-white/80 px-2 py-1"
        >
          {{ item.code }}
        </span>
        <button
          v-if="hasFailedOverflow"
          type="button"
          class="inline-flex rounded border border-emerald-300 bg-white px-2 py-1 text-[11px] font-medium text-emerald-700 hover:bg-emerald-100"
          @click="failedListExpanded = !failedListExpanded"
        >
          {{ failedListExpanded ? "收起" : `展开全部（${failedItems.length}）` }}
        </button>
      </div>
    </section>

    <!-- Choose / create group dialog -->
    <div
      v-if="dialogOpen"
      class="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/40 p-4 sm:items-center"
      @click.self="closeDialog"
    >
      <div class="w-full max-w-3xl rounded-xl bg-white shadow-xl">
        <header class="flex items-center justify-between border-b border-gray-100 px-5 py-3">
          <h2 class="text-base font-semibold text-gray-900">{{ typeLabel }}批量入组</h2>
          <button
            type="button"
            class="rounded-md p-1 text-gray-400 hover:bg-gray-100 hover:text-gray-600"
            @click="closeDialog"
          >
            <svg class="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
            </svg>
          </button>
        </header>

        <div class="max-h-[70vh] space-y-5 overflow-y-auto px-5 py-4">
          <section class="rounded-lg border border-gray-200 bg-gray-50 p-3">
            <div class="text-xs font-medium text-gray-500">已选择标的</div>
            <div class="mt-1 text-sm text-gray-700">{{ selected.length }} 条</div>
            <div class="mt-3 flex flex-wrap gap-2">
              <span
                v-for="item in selectedPreview"
                :key="item.code"
                class="inline-flex items-center gap-1 rounded-full bg-white px-2.5 py-1 text-xs text-gray-700 ring-1 ring-gray-200"
              >
                <span class="font-medium text-gray-900">{{ item.name ?? item.code }}</span>
                <span class="font-mono text-gray-400">{{ item.code }}</span>
              </span>
              <button
                v-if="hasSelectedOverflow"
                type="button"
                class="inline-flex items-center rounded-full border border-gray-300 bg-white px-2.5 py-1 text-xs font-medium text-gray-600 hover:bg-gray-100"
                @click="selectedListExpanded = !selectedListExpanded"
              >
                {{ selectedListExpanded ? "收起" : `展开全部（${selected.length}）` }}
              </button>
            </div>
          </section>

          <section>
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h3 class="text-sm font-semibold text-gray-700">目标分组</h3>
              <span class="text-xs text-gray-400">仅显示当前品种分组</span>
            </div>

            <p
              v-if="groups.length === 0"
              class="mt-2 rounded-md bg-amber-50 px-3 py-2 text-sm text-amber-700"
            >
              还没有这个品种的分组，可以先新建一个。
            </p>

            <div class="mt-3">
              <select
                v-model="selectedGroupId"
                class="w-full rounded-md border border-gray-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
              >
                <option :value="null" disabled>请选择目标分组</option>
                <option v-for="group in groups" :key="group.id" :value="group.id">
                  {{ group.name }}
                </option>
              </select>
            </div>

            <div class="mt-2 flex flex-wrap gap-2">
              <button
                v-for="group in groups"
                :key="group.id"
                type="button"
                class="rounded-full border px-3 py-1.5 text-sm transition"
                :class="
                  selectedGroupId === group.id
                    ? 'border-emerald-600 bg-emerald-50 text-emerald-700'
                    : 'border-gray-200 bg-white text-gray-600 hover:bg-gray-50'
                "
                @click="selectedGroupId = group.id"
              >
                {{ group.name }}
              </button>
            </div>

            <div class="mt-4 flex flex-wrap items-center gap-2">
              <input
                v-model="newGroupName"
                type="text"
                class="min-w-0 flex-1 rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
                placeholder="新建分组，如 持仓候选"
                @keyup.enter="handleCreateGroup"
              />
              <button
                type="button"
                class="rounded-md border border-emerald-600 px-3 py-2 text-sm font-medium text-emerald-700 transition hover:bg-emerald-50 disabled:opacity-40"
                :disabled="creatingGroup"
                @click="handleCreateGroup"
              >
                {{ creatingGroup ? "创建中..." : "新建并选中" }}
              </button>
            </div>
          </section>

          <p v-if="error" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>
        </div>

        <footer class="flex justify-end gap-2 border-t border-gray-100 px-5 py-3">
          <button
            type="button"
            class="rounded-md border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 transition hover:bg-gray-50"
            @click="closeDialog"
          >
            取消
          </button>
          <button
            type="button"
            class="rounded-md bg-emerald-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-emerald-700 disabled:cursor-not-allowed disabled:bg-gray-300"
            :disabled="!selectedGroup || selected.length === 0"
            @click="openConfirm"
          >
            下一步确认
          </button>
        </footer>
      </div>
    </div>

    <!-- Confirmation dialog -->
    <div
      v-if="confirmOpen"
      class="fixed inset-0 z-[60] flex items-start justify-center overflow-y-auto bg-black/50 p-4 sm:items-center"
      @click.self="closeConfirm"
    >
      <div class="w-full max-w-2xl rounded-xl bg-white shadow-xl">
        <header class="flex items-center justify-between border-b border-gray-100 px-5 py-3">
          <h2 class="text-base font-semibold text-gray-900">确认批量入组</h2>
          <button
            type="button"
            class="rounded-md p-1 text-gray-400 hover:bg-gray-100 hover:text-gray-600"
            @click="closeConfirm"
          >
            <svg class="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
            </svg>
          </button>
        </header>

        <div class="space-y-4 px-5 py-4">
          <div class="rounded-lg border border-emerald-300 bg-emerald-50 px-4 py-3">
            <div class="text-xs font-medium text-emerald-700">目标分组</div>
            <div class="mt-2 inline-flex items-center gap-2 rounded-full border border-emerald-600 bg-white px-3 py-1.5 text-sm font-medium text-emerald-700">
              <span>{{ selectedGroup?.name }}</span>
              <span class="rounded-full bg-emerald-50 px-2 py-0.5 text-xs">将被加入</span>
            </div>
          </div>

          <div class="rounded-lg border border-gray-200 bg-gray-50 p-3">
            <div class="text-xs font-medium text-gray-500">本次将处理</div>
            <div class="mt-1 text-sm text-gray-700">{{ selected.length }} 条标的</div>
            <div class="mt-3 flex flex-wrap gap-2">
              <span
                v-for="item in confirmPreview"
                :key="`${item.code}-confirm`"
                class="inline-flex items-center gap-1 rounded-full bg-white px-2.5 py-1 text-xs text-gray-700 ring-1 ring-gray-200"
              >
                <span class="font-medium text-gray-900">{{ item.name ?? item.code }}</span>
                <span class="font-mono text-gray-400">{{ item.code }}</span>
              </span>
              <button
                v-if="hasSelectedOverflow"
                type="button"
                class="inline-flex items-center rounded-full border border-gray-300 bg-white px-2.5 py-1 text-xs font-medium text-gray-600 hover:bg-gray-100"
                @click="confirmListExpanded = !confirmListExpanded"
              >
                {{ confirmListExpanded ? "收起" : `展开全部（${selected.length}）` }}
              </button>
            </div>
          </div>

          <p v-if="error" class="rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>
        </div>

        <footer class="flex justify-end gap-2 border-t border-gray-100 px-5 py-3">
          <button
            type="button"
            class="rounded-md border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 transition hover:bg-gray-50"
            :disabled="loading"
            @click="closeConfirm"
          >
            返回修改
          </button>
          <button
            type="button"
            class="rounded-md bg-emerald-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-emerald-700 disabled:cursor-not-allowed disabled:bg-gray-300"
            :disabled="loading"
            @click="submit"
          >
            {{ loading ? "提交中..." : "确认加入" }}
          </button>
        </footer>
      </div>
    </div>
  </div>
</template>
