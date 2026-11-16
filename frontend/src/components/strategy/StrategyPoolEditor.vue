<script setup lang="ts">
import { computed, watch } from "vue"
import type { InstrumentType } from "../../api/instruments"
import type { PoolKind } from "../../api/strategies"
import type { StrategyPool } from "../../api/strategyPools"
import { poolNameState, poolNamesSession, usePoolNames } from "../../composables/usePoolNames"
import { INSTRUMENT_TYPE_LABELS as TYPE_LABELS } from "../../utils/instrumentCode"

export interface PoolValue {
  kind: PoolKind
  poolId: number | null
}

// Chooses a strategy's pool: the preset's default pool or a strategy pool (managed on the 标的池 tab).
const props = defineProps<{
  pools: StrategyPool[]
  /** The selected preset's default pool, in source order, named for the signed-in user (meta). */
  presetPool: { type: InstrumentType; code: string; name: string }[]
  /** The strategy's stored pool when it no longer exists. */
  missingPoolId?: number | null
}>()
const model = defineModel<PoolValue>({ required: true })
const emit = defineEmits<{ refresh: [] }>()
const { resolveNames } = usePoolNames({ share: true })

const selected = computed(() => props.pools.find((p) => p.id === model.value.poolId) ?? null)

watch(
  () => [selected.value?.members, poolNamesSession()] as const,
  ([members]) => {
    if (members?.length) void resolveNames(members)
  },
  { immediate: true },
)

function nameOf(type: string, code: string): string {
  const state = poolNameState(type, code)
  if (state?.status === "ok") return state.name
  return state?.status === "loading" ? "…" : "—"
}

function setKind(kind: PoolKind): void {
  model.value = { ...model.value, kind }
}

function setPool(event: Event): void {
  const value = (event.target as HTMLSelectElement).value
  model.value = { ...model.value, poolId: value === "" ? null : Number(value) }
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
        <input type="radio" :checked="model.kind === 'pool'" @change="setKind('pool')" />
        自定义标的池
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
      <p class="text-xs text-gray-500">顺序即同分时的优先顺序；更换预设会随之更换标的池（并重新回放）。</p>
    </template>

    <template v-else>
      <div class="flex flex-wrap items-center gap-2">
        <select
          :value="model.poolId ?? ''"
          class="min-w-56 rounded border border-gray-300 px-3 py-2"
          @change="setPool"
        >
          <option value="">选择标的池…</option>
          <option v-for="p in pools" :key="p.id" :value="p.id">{{ p.name }}（{{ p.members.length }} 只）</option>
        </select>
        <button type="button" class="text-xs text-gray-600 underline" title="在其他标签页新建/修改标的池后刷新" @click="emit('refresh')">
          刷新
        </button>
        <router-link
          :to="{ name: 'admin-strategies', query: { tab: 'pools' } }"
          target="_blank"
          class="text-xs text-blue-600 underline"
        >
          管理标的池
        </router-link>
      </div>
      <p
        v-if="missingPoolId != null && model.poolId === missingPoolId && !selected"
        class="rounded border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800"
      >
        原标的池（#{{ missingPoolId }}）已删除，请重新选择。
      </p>
      <ol v-if="selected?.members.length" class="max-h-60 divide-y divide-gray-100 overflow-y-auto rounded border border-gray-200">
        <li v-for="(m, i) in selected.members" :key="m.code" class="flex items-center gap-2 px-3 py-1.5">
          <span class="w-6 text-xs text-gray-400">{{ i + 1 }}</span>
          <span class="font-mono">{{ m.code }}</span>
          <span class="flex-1 text-xs text-gray-500">{{ nameOf(m.type, m.code) }}</span>
          <span class="text-xs text-gray-400">{{ TYPE_LABELS[m.type] ?? m.type }}</span>
        </li>
      </ol>
      <p v-else-if="selected" class="text-xs text-amber-700">该标的池为空，请先在「标的池」中添加标的。</p>
      <p class="text-xs text-gray-500">
        每次运行按标的池当前成员（按列表顺序）续算；成员变化不清空模拟账户，移出但仍持有的标的按规则卖出，新成员数据足够后参与排名。更换标的池会清空模拟账户并重新回放。
      </p>
    </template>
  </div>
</template>
