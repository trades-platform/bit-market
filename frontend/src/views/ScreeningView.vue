<script setup lang="ts">
import { computed, ref, watch } from "vue"
import { useRoute, useRouter } from "vue-router"
import {
  screeningStrategies,
  resolveStrategyId,
  getStrategy,
  rememberStrategy,
} from "../composables/useScreeningStrategies"

const route = useRoute()
const router = useRouter()

const activeId = ref(resolveStrategyId(route.query.strategy as string | undefined))
const activeStrategy = computed(() => getStrategy(activeId.value))

function selectStrategy(id: string): void {
  if (id === activeId.value) return
  activeId.value = id
  rememberStrategy(id)
  // replace (not push) so flipping strategies doesn't add a history entry per toggle
  void router.replace({ query: { ...route.query, strategy: id } })
}

// Back/forward (or any external change to ?strategy=) resyncs the dropdown.
watch(
  () => route.query.strategy as string | undefined,
  (param) => {
    const resolved = resolveStrategyId(param)
    if (resolved !== activeId.value) activeId.value = resolved
  },
)
</script>

<template>
  <div>
    <header class="mb-4 flex flex-wrap items-center gap-3">
      <label class="flex items-center gap-2 text-sm">
        <span class="text-gray-700">策略</span>
        <select
          :value="activeId"
          class="rounded border border-gray-300 px-3 py-2 text-sm"
          @change="selectStrategy(($event.target as HTMLSelectElement).value)"
        >
          <option v-for="s in screeningStrategies" :key="s.id" :value="s.id">{{ s.label }}</option>
        </select>
      </label>
      <span class="text-sm text-gray-400">{{ activeStrategy.description }}</span>
    </header>

    <component :is="activeStrategy.component" />
  </div>
</template>
