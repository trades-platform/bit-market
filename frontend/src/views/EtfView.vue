<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue"
import { listGroups, type Group } from "../api/groups"
import {
  getScreeners,
  runScreen,
  type ScreenerDescriptor,
  type ScreenerParamSpec,
  type FrequencyOption,
  type ScreenRun,
} from "../api/screening"

// ETF-scoped screening: only ETF groups are offered, so every run filters ETFs.
const groups = ref<Group[]>([])
const selectedGroupIds = ref<number[]>([])

const screeners = ref<ScreenerDescriptor[]>([])
const frequencies = ref<FrequencyOption[]>([])
const screenerName = ref("")
const frequency = ref("1d")
const paramValues = ref<Record<string, unknown>>({})

const showDialog = ref(false)
const loading = ref(false)
const configError = ref("")
const error = ref("")
const result = ref<ScreenRun | null>(null)

const activeScreener = computed(() =>
  screeners.value.find((s) => s.name === screenerName.value),
)
const params = computed<ScreenerParamSpec[]>(() => activeScreener.value?.params ?? [])

// Cross-field guard mirroring the backend ma_cross rule: fast < slow.
const fastSlowInvalid = computed(() => {
  const fast = paramValues.value.fast
  const slow = paramValues.value.slow
  return typeof fast === "number" && typeof slow === "number" && fast >= slow
})

const allSelected = computed(
  () => groups.value.length > 0 && selectedGroupIds.value.length === groups.value.length,
)

const canRun = computed(
  () =>
    selectedGroupIds.value.length > 0 &&
    !!screenerName.value &&
    !fastSlowInvalid.value &&
    !loading.value,
)

function resetParams(spec: ScreenerDescriptor | undefined) {
  const next: Record<string, unknown> = {}
  for (const p of spec?.params ?? []) next[p.name] = p.default
  paramValues.value = next
}

watch(screenerName, () => resetParams(activeScreener.value))

onMounted(async () => {
  try {
    const [groupList, catalog] = await Promise.all([listGroups("etf"), getScreeners()])
    groups.value = groupList
    // Default to screening across every ETF group.
    selectedGroupIds.value = groupList.map((g) => g.id)
    screeners.value = catalog.screeners
    frequencies.value = catalog.frequencies
    if (catalog.frequencies.length) frequency.value = catalog.frequencies[0].value
    if (catalog.screeners.length) {
      screenerName.value = catalog.screeners[0].name
      resetParams(catalog.screeners[0])
    }
  } catch {
    configError.value = "加载筛选配置失败"
  }
})

function toggleGroup(id: number) {
  const idx = selectedGroupIds.value.indexOf(id)
  if (idx === -1) selectedGroupIds.value.push(id)
  else selectedGroupIds.value.splice(idx, 1)
}

function toggleAll() {
  selectedGroupIds.value = allSelected.value ? [] : groups.value.map((g) => g.id)
}

function snapshotText(snapshot: Record<string, unknown>): string {
  return Object.entries(snapshot)
    .map(([k, v]) => `${k}=${v}`)
    .join("  ")
}

function openDialog() {
  error.value = ""
  showDialog.value = true
}

async function run() {
  if (!canRun.value) return
  loading.value = true
  error.value = ""
  try {
    result.value = await runScreen({
      group_ids: selectedGroupIds.value,
      screener: screenerName.value,
      frequency: frequency.value,
      params: { ...paramValues.value },
    })
    showDialog.value = false
  } catch (e: unknown) {
    const detail =
      (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
    error.value = detail || "筛选失败"
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div>
    <div class="flex items-center justify-between gap-3">
      <button
        type="button"
        @click="openDialog"
        class="inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-blue-700"
      >
        <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
          <path stroke-linecap="round" stroke-linejoin="round" d="M3 4h18M6 12h12M10 20h4" />
        </svg>
        筛选
      </button>
      <span v-if="result" class="text-sm text-gray-500">
        命中 <strong class="text-gray-900">{{ result.results.length }}</strong>
        · 已评估 {{ result.evaluated }}
        <template v-if="result.skipped.length"> · 跳过 {{ result.skipped.length }}</template>
      </span>
    </div>

    <p v-if="configError" class="mt-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ configError }}
    </p>

    <!-- Results table -->
    <section class="mt-4 overflow-x-auto rounded-xl border border-gray-200 bg-white shadow-sm">
      <table v-if="result && result.results.length" class="w-full min-w-[640px] text-left text-sm">
        <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500">
          <tr>
            <th class="px-4 py-3 font-medium">代码</th>
            <th class="px-4 py-3 font-medium">名称</th>
            <th class="px-4 py-3 font-medium">评分</th>
            <th class="px-4 py-3 font-medium">指标</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in result.results" :key="r.code" class="border-b border-gray-100">
            <td class="px-4 py-2 font-mono text-gray-900">{{ r.code }}</td>
            <td class="px-4 py-2 text-gray-700">{{ r.name }}</td>
            <td class="px-4 py-2 text-gray-900">{{ r.score.toFixed(4) }}</td>
            <td class="px-4 py-2 text-xs text-gray-500">{{ snapshotText(r.snapshot) }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="result" class="px-4 py-10 text-center text-sm text-gray-400">
        没有命中的 ETF。
      </p>
      <p v-else class="px-4 py-10 text-center text-sm text-gray-400">
        点击「筛选」选择指标与周期，运行后在此查看结果。
      </p>
    </section>

    <!-- Filter dialog -->
    <div
      v-if="showDialog"
      class="fixed inset-0 z-40 flex items-start justify-center overflow-y-auto bg-black/40 p-4 sm:items-center"
      @click.self="showDialog = false"
    >
      <div class="w-full max-w-lg rounded-xl bg-white shadow-xl">
        <header class="flex items-center justify-between border-b border-gray-100 px-5 py-3">
          <h2 class="text-base font-semibold text-gray-900">ETF 筛选</h2>
          <button
            type="button"
            class="rounded-md p-1 text-gray-400 hover:bg-gray-100 hover:text-gray-600"
            @click="showDialog = false"
          >
            <svg class="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
            </svg>
          </button>
        </header>

        <div class="max-h-[70vh] space-y-6 overflow-y-auto px-5 py-4">
          <!-- ETF groups -->
          <div>
            <div class="flex items-center justify-between">
              <h3 class="text-sm font-semibold text-gray-700">ETF 分组</h3>
              <button
                v-if="groups.length"
                type="button"
                class="text-xs font-medium text-blue-600 hover:text-blue-700"
                @click="toggleAll"
              >
                {{ allSelected ? "全不选" : "全选" }}
              </button>
            </div>
            <p v-if="groups.length === 0" class="mt-2 text-sm text-gray-400">
              暂无 ETF 分组，请先在 ETF 管理中创建分组并添加 ETF。
            </p>
            <div class="mt-2 max-h-40 space-y-1 overflow-y-auto">
              <label
                v-for="g in groups"
                :key="g.id"
                class="flex items-center gap-2 rounded-md px-2 py-1.5 text-sm hover:bg-gray-50"
              >
                <input
                  type="checkbox"
                  :checked="selectedGroupIds.includes(g.id)"
                  @change="toggleGroup(g.id)"
                  class="h-4 w-4 rounded border-gray-300 text-blue-600"
                />
                <span class="text-gray-700">{{ g.name }}</span>
              </label>
            </div>
          </div>

          <!-- Period -->
          <div>
            <h3 class="text-sm font-semibold text-gray-700">K线周期</h3>
            <div class="mt-2 inline-flex rounded-lg border border-gray-200 bg-gray-50 p-0.5">
              <button
                v-for="f in frequencies"
                :key="f.value"
                type="button"
                @click="frequency = f.value"
                :class="[
                  'rounded-md px-4 py-1.5 text-sm font-medium transition',
                  frequency === f.value
                    ? 'bg-white text-blue-600 shadow-sm'
                    : 'text-gray-500 hover:text-gray-700',
                ]"
              >
                {{ f.label }}
              </button>
            </div>
          </div>

          <!-- Indicator / strategy -->
          <div>
            <h3 class="text-sm font-semibold text-gray-700">指标</h3>
            <select
              v-model="screenerName"
              class="mt-2 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
            >
              <option v-for="s in screeners" :key="s.name" :value="s.name">
                {{ s.label }} ({{ s.name }})
              </option>
            </select>
            <p v-if="activeScreener?.description" class="mt-2 text-xs leading-relaxed text-gray-400">
              {{ activeScreener.description }}
            </p>
          </div>

          <!-- Dynamic parameters -->
          <div v-if="params.length" class="space-y-4 rounded-lg bg-gray-50 p-4">
            <h4 class="text-xs font-semibold uppercase tracking-wide text-gray-400">参数</h4>
            <div class="grid grid-cols-2 gap-3">
              <div
                v-for="p in params"
                :key="p.name"
                :class="p.type === 'enum' ? 'col-span-2' : 'col-span-1'"
              >
                <label class="block text-sm">
                  <span class="text-gray-600">{{ p.label }}</span>

                  <!-- Enum → segmented buttons -->
                  <div
                    v-if="p.type === 'enum'"
                    class="mt-1 inline-flex w-full rounded-lg border border-gray-200 bg-white p-0.5"
                  >
                    <button
                      v-for="opt in p.options || []"
                      :key="String(opt.value)"
                      type="button"
                      @click="paramValues[p.name] = opt.value"
                      :class="[
                        'flex-1 rounded-md px-3 py-1.5 text-sm font-medium transition',
                        paramValues[p.name] === opt.value
                          ? 'bg-blue-600 text-white shadow-sm'
                          : 'text-gray-600 hover:bg-gray-50',
                      ]"
                    >
                      {{ opt.label }}
                    </button>
                  </div>

                  <!-- Numeric → number input -->
                  <input
                    v-else
                    v-model.number="paramValues[p.name]"
                    type="number"
                    :min="p.min ?? undefined"
                    :max="p.max ?? undefined"
                    :step="p.type === 'float' ? 'any' : 1"
                    class="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
                  />
                </label>
                <p v-if="p.help" class="mt-1 text-xs text-gray-400">{{ p.help }}</p>
              </div>
            </div>
            <p v-if="fastSlowInvalid" class="text-xs text-amber-600">
              快线周期必须小于慢线周期。
            </p>
          </div>

          <p v-if="error" class="text-sm text-red-600">{{ error }}</p>
        </div>

        <footer class="flex justify-end gap-2 border-t border-gray-100 px-5 py-3">
          <button
            type="button"
            class="rounded-md border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 transition hover:bg-gray-50"
            @click="showDialog = false"
          >
            取消
          </button>
          <button
            type="button"
            :disabled="!canRun"
            @click="run"
            class="rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-gray-300"
          >
            {{ loading ? "筛选中..." : "运行筛选" }}
          </button>
        </footer>
      </div>
    </div>
  </div>
</template>
