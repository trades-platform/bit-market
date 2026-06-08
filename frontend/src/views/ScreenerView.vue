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

const groups = ref<Group[]>([])
const selectedGroupIds = ref<number[]>([])

const screeners = ref<ScreenerDescriptor[]>([])
const frequencies = ref<FrequencyOption[]>([])
const screenerName = ref("")
const frequency = ref("1d")
const paramValues = ref<Record<string, unknown>>({})

const loading = ref(false)
const error = ref("")
const result = ref<ScreenRun | null>(null)

const activeScreener = computed(() =>
  screeners.value.find((s) => s.name === screenerName.value),
)
const params = computed<ScreenerParamSpec[]>(() => activeScreener.value?.params ?? [])

// Generic cross-field guard: if a screener exposes both `fast` and `slow`,
// require fast < slow (matches the backend's validation for ma_cross).
const fastSlowInvalid = computed(() => {
  const fast = paramValues.value.fast
  const slow = paramValues.value.slow
  return typeof fast === "number" && typeof slow === "number" && fast >= slow
})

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
    const [groupList, catalog] = await Promise.all([listGroups(), getScreeners()])
    groups.value = groupList
    screeners.value = catalog.screeners
    frequencies.value = catalog.frequencies
    if (catalog.frequencies.length) frequency.value = catalog.frequencies[0].value
    if (catalog.screeners.length) {
      screenerName.value = catalog.screeners[0].name
      resetParams(catalog.screeners[0])
    }
  } catch {
    error.value = "加载筛选配置失败"
  }
})

function toggleGroup(id: number) {
  const idx = selectedGroupIds.value.indexOf(id)
  if (idx === -1) selectedGroupIds.value.push(id)
  else selectedGroupIds.value.splice(idx, 1)
}

function snapshotText(snapshot: Record<string, unknown>): string {
  return Object.entries(snapshot)
    .map(([k, v]) => `${k}=${v}`)
    .join("  ")
}

const groupTypeLabels: Record<string, string> = {
  etf: "ETF",
  cn_stock: "A股",
  hk_stock: "港股",
  us_stock: "美股",
  futures: "期货",
}

function groupTypeLabel(type: string): string {
  return groupTypeLabels[type] ?? type
}

async function run() {
  if (!canRun.value) return
  loading.value = true
  error.value = ""
  result.value = null
  try {
    result.value = await runScreen({
      group_ids: selectedGroupIds.value,
      screener: screenerName.value,
      frequency: frequency.value,
      params: { ...paramValues.value },
    })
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
    <h1 class="text-2xl font-bold text-gray-900">策略筛选</h1>
    <p class="mt-1 text-gray-500">选择一批分组，对其中的标的运行策略筛选。</p>

    <div class="mt-6 grid gap-6 lg:grid-cols-3">
      <!-- Controls -->
      <section class="space-y-6 rounded-xl border border-gray-200 bg-white p-5 shadow-sm lg:col-span-1">
        <!-- Groups -->
        <div>
          <h2 class="text-sm font-semibold text-gray-700">分组</h2>
          <p v-if="groups.length === 0" class="mt-2 text-sm text-gray-400">暂无分组</p>
          <div class="mt-2 max-h-48 space-y-1 overflow-y-auto">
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
              <span
                class="rounded bg-gray-100 px-1.5 py-0.5 text-xs font-medium text-gray-500"
              >
                {{ groupTypeLabel(g.type) }}
              </span>
              <span class="text-gray-700">{{ g.name }}</span>
            </label>
          </div>
        </div>

        <!-- Frequency -->
        <div>
          <h2 class="text-sm font-semibold text-gray-700">K线周期</h2>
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

        <!-- Strategy -->
        <div>
          <h2 class="text-sm font-semibold text-gray-700">策略</h2>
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
          <h3 class="text-xs font-semibold uppercase tracking-wide text-gray-400">参数</h3>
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

        <button
          :disabled="!canRun"
          @click="run"
          class="w-full rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-gray-300"
        >
          {{ loading ? "筛选中..." : "运行筛选" }}
        </button>
        <p v-if="error" class="text-sm text-red-600">{{ error }}</p>
      </section>

      <!-- Results -->
      <section class="rounded-xl border border-gray-200 bg-white p-5 shadow-sm lg:col-span-2">
        <div v-if="result">
          <div class="flex flex-wrap items-center gap-4 text-sm text-gray-500">
            <span>命中 <strong class="text-gray-900">{{ result.results.length }}</strong></span>
            <span>已评估 {{ result.evaluated }}</span>
            <span v-if="result.skipped.length">跳过 {{ result.skipped.length }}</span>
          </div>

          <table v-if="result.results.length" class="mt-4 w-full text-left text-sm">
            <thead class="border-b border-gray-200 text-gray-500">
              <tr>
                <th class="py-2 font-medium">代码</th>
                <th class="py-2 font-medium">名称</th>
                <th class="py-2 font-medium">评分</th>
                <th class="py-2 font-medium">指标</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="r in result.results"
                :key="r.code"
                class="border-b border-gray-100"
              >
                <td class="py-2 font-mono text-gray-900">{{ r.code }}</td>
                <td class="py-2 text-gray-700">{{ r.name }}</td>
                <td class="py-2 text-gray-900">{{ r.score.toFixed(4) }}</td>
                <td class="py-2 text-xs text-gray-500">{{ snapshotText(r.snapshot) }}</td>
              </tr>
            </tbody>
          </table>
          <p v-else class="mt-4 text-sm text-gray-400">没有命中的标的。</p>
        </div>
        <p v-else class="text-sm text-gray-400">选择分组与策略后运行筛选。</p>
      </section>
    </div>
  </div>
</template>
