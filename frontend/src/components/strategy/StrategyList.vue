<script setup lang="ts">
import { computed } from "vue"
import type { PresetFamily, Strategy, StrategyPreset } from "../../api/strategies"
import type { StrategyPool } from "../../api/strategyPools"
import type { RunNowState } from "../../composables/useStrategies"
import {
  type CategoryFilter,
  type PoolFilter,
  type StatusFilter,
  type StrategyFilters,
  categoryOptions,
  emptyFilters,
  filterStrategies,
  isFiltered,
  poolOptions,
  presetFamily,
  presetOptions,
} from "../../utils/strategyFilter"
import { lastRunClass, lastRunText, poolText, presetLabel, signalTimeLabel } from "../../utils/strategyFormat"
import { strategyDetailRoute } from "../../utils/strategyRoutes"

// The strategy table: one row per strategy with its last run; every action is emitted. A plain click
// on a strategy's name or 详细结果 asks the page to show its detail (`open`, with the ids the table
// shows, in order, to step through); both are real links to the detail page, so middle-click,
// Ctrl/⌘+click and 在新标签页中打开 still open that page in a new tab.
const props = defineProps<{
  strategies: Strategy[]
  presets: StrategyPreset[]
  presetFamilies: PresetFamily[]
  pools: StrategyPool[]
  runNow: Record<number, RunNowState>
}>()

// Owned by the page, so it outlives this list across the 策略 ↔ 标的池 tab switch.
const filters = defineModel<StrategyFilters>("filters", { required: true })

const emit = defineEmits<{
  create: []
  open: [strategyId: number, navIds: number[]]
  edit: [strategy: Strategy]
  run: [strategy: Strategy]
  toggle: [strategy: Strategy]
  delete: [strategy: Strategy]
}>()

function patch(values: Partial<StrategyFilters>): void {
  filters.value = { ...filters.value, ...values }
}

const search = computed({ get: () => filters.value.search, set: (search: string) => patch({ search }) })
const category = computed({
  get: () => filters.value.category,
  set: (category: CategoryFilter) => patch({ category }),
})
const family = computed({
  get: () => filters.value.family,
  // A family change drops a selected preset outside it (an unknown key belongs to none).
  set: (family: string) => {
    const preset = filters.value.preset
    const keep = !family || !preset || presetFamily(props.presets, preset) === family
    patch({ family, preset: keep ? preset : "" })
  },
})
const preset = computed({ get: () => filters.value.preset, set: (preset: string) => patch({ preset }) })
const pool = computed({ get: () => filters.value.pool, set: (pool: PoolFilter) => patch({ pool }) })
const status = computed({ get: () => filters.value.status, set: (status: StatusFilter) => patch({ status }) })

const visible = computed(() => filterStrategies(props.strategies, filters.value, props.presets))
const categoryChoices = computed(() => categoryOptions(props.strategies, filters.value.category))
const presetChoices = computed(() =>
  presetOptions(props.presets, props.strategies, filters.value.family, filters.value.preset),
)
const poolChoices = computed(() => poolOptions(props.pools, props.strategies, filters.value.pool))
const filtered = computed(() => isFiltered(filters.value))

function open(id: number): void {
  emit("open", id, visible.value.map((s) => s.id))
}

function familyLabel(key: string): string {
  return props.presets.find((p) => p.key === key)?.family_label ?? ""
}

function waiting(s: Strategy): boolean {
  return props.runNow[s.id]?.phase === "waiting"
}
</script>

<template>
  <section class="rounded-lg border border-gray-200">
    <header class="flex items-center justify-between border-b border-gray-100 px-4 py-3">
      <h3 class="text-sm font-medium text-gray-900">策略列表</h3>
      <button
        type="button"
        class="rounded bg-blue-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-700"
        @click="emit('create')"
      >
        ＋ 新建策略
      </button>
    </header>
    <p v-if="strategies.length === 0" class="px-4 py-6 text-sm text-gray-500">暂无策略。</p>
    <div v-else class="flex flex-wrap items-center gap-2 border-b border-gray-100 px-4 py-3">
      <input
        v-model="search"
        type="search"
        placeholder="搜索名称 / 分类 / 预设 / 标的池…"
        class="w-56 rounded border border-gray-300 px-3 py-2 text-sm"
      />
      <select v-model="category" class="min-w-0 max-w-full sm:max-w-56 rounded border border-gray-300 px-3 py-2 text-sm" title="分类">
        <option v-for="o in categoryChoices" :key="o.value" :value="o.value">{{ o.label }}</option>
      </select>
      <select v-model="family" class="min-w-0 max-w-full sm:max-w-56 rounded border border-gray-300 px-3 py-2 text-sm" title="预设家族">
        <option value="">全部家族</option>
        <option v-for="f in presetFamilies" :key="f.key" :value="f.key">{{ f.label }}</option>
      </select>
      <select v-model="preset" class="min-w-0 max-w-full sm:max-w-56 rounded border border-gray-300 px-3 py-2 text-sm" title="预设">
        <option value="">全部预设</option>
        <option v-for="o in presetChoices" :key="o.key" :value="o.key">{{ o.label }}</option>
      </select>
      <select v-model="pool" class="min-w-0 max-w-full sm:max-w-56 rounded border border-gray-300 px-3 py-2 text-sm" title="标的池">
        <option v-for="o in poolChoices" :key="o.value" :value="o.value">{{ o.label }}</option>
      </select>
      <select v-model="status" class="min-w-0 max-w-full sm:max-w-56 rounded border border-gray-300 px-3 py-2 text-sm" title="状态">
        <option value="all">全部状态</option>
        <option value="enabled">启用</option>
        <option value="disabled">停用</option>
      </select>
      <button
        type="button"
        class="rounded border border-gray-300 px-3 py-2 text-sm text-gray-700 hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-50"
        :disabled="!filtered"
        @click="filters = emptyFilters()"
      >
        重置
      </button>
      <span class="ml-auto text-xs text-gray-400">共 {{ visible.length }} / {{ strategies.length }} 条</span>
    </div>
    <p v-if="strategies.length > 0 && visible.length === 0" class="px-4 py-6 text-sm text-gray-500">没有匹配的策略。</p>
    <div v-else-if="strategies.length > 0" class="overflow-x-auto">
      <table class="min-w-full text-sm">
        <thead class="bg-gray-50 text-left text-xs text-gray-500">
          <tr>
            <th class="px-3 py-2 font-medium">名称</th>
            <th class="px-3 py-2 font-medium">预设</th>
            <th class="px-3 py-2 font-medium">标的池</th>
            <th class="px-3 py-2 font-medium">起始日</th>
            <th class="px-3 py-2 font-medium">信号</th>
            <th class="px-3 py-2 font-medium">最近运行</th>
            <th class="px-3 py-2 font-medium">告警</th>
            <th class="px-3 py-2 font-medium">状态</th>
            <th class="px-3 py-2 font-medium">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="s in visible" :key="s.id" class="border-t border-gray-100 hover:bg-blue-50/40">
            <td class="px-3 py-2 font-medium">
              <router-link v-slot="{ href }" :to="strategyDetailRoute(s.id)" custom>
                <a :href="href" class="text-gray-900 no-underline hover:text-blue-700 hover:underline" @click.left.exact.prevent="open(s.id)">
                  {{ s.name }}
                </a>
              </router-link>
              <button
                v-if="s.category"
                type="button"
                class="ml-1.5 rounded bg-indigo-50 px-1.5 text-xs font-normal text-indigo-700 hover:bg-indigo-100"
                title="按此分类筛选"
                @click="category = `cat:${s.category}`"
              >
                {{ s.category }}
              </button>
            </td>
            <td class="px-3 py-2 text-gray-600">
              {{ presetLabel(presets, s.preset) }}
              <span v-if="familyLabel(s.preset)" class="block text-xs text-gray-400">{{ familyLabel(s.preset) }}</span>
            </td>
            <td class="px-3 py-2" :class="s.pool_missing || s.pool_size === 0 ? 'text-red-600' : 'text-gray-600'">{{ poolText(s, presets) }}</td>
            <td class="px-3 py-2 text-gray-600">{{ s.start_date }}</td>
            <td class="px-3 py-2 text-gray-600">{{ signalTimeLabel(s.signal_time) }}</td>
            <td class="px-3 py-2" :class="lastRunClass(s)">{{ lastRunText(s) }}</td>
            <td class="px-3 py-2 text-gray-600">{{ s.alert_enabled ? "开" : "关" }}</td>
            <td class="px-3 py-2">
              <span
                class="rounded px-2 py-0.5 text-xs"
                :class="s.enabled ? 'bg-green-100 text-green-700' : 'bg-gray-100 text-gray-500'"
              >
                {{ s.enabled ? "启用" : "停用" }}
              </span>
            </td>
            <td class="px-3 py-2">
              <div class="flex flex-wrap gap-1">
                <router-link v-slot="{ href }" :to="strategyDetailRoute(s.id)" custom>
                  <a
                    :href="href"
                    class="rounded border border-gray-300 px-2 py-0.5 text-xs text-gray-700 no-underline hover:bg-gray-50"
                    @click.left.exact.prevent="open(s.id)"
                  >
                    详细结果
                  </a>
                </router-link>
                <button
                  type="button"
                  class="rounded border border-blue-300 px-2 py-0.5 text-xs text-blue-600 disabled:opacity-50"
                  :disabled="waiting(s)"
                  @click="emit('run', s)"
                >
                  {{ waiting(s) ? "等待中…" : "立即运行" }}
                </button>
                <button type="button" class="rounded border border-gray-300 px-2 py-0.5 text-xs text-gray-700" @click="emit('edit', s)">编辑</button>
                <button type="button" class="rounded border border-gray-300 px-2 py-0.5 text-xs text-gray-700" @click="emit('toggle', s)">
                  {{ s.enabled ? "停用" : "启用" }}
                </button>
                <button type="button" class="rounded border border-red-300 px-2 py-0.5 text-xs text-red-600" @click="emit('delete', s)">删除</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>
