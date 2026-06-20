<script setup lang="ts">
import { computed, ref } from "vue"
import type { ScreenPreset } from "../../api/screeningPresets"

const props = withDefaults(
  defineProps<{
    presets: ScreenPreset[]
    loadError?: string
    canSave?: boolean
    warnings?: string[]
    fullyInvalid?: boolean
    // Past this many presets the chip row collapses into a dropdown.
    threshold?: number
  }>(),
  { loadError: "", canSave: false, warnings: () => [], fullyInvalid: false, threshold: 6 },
)

const emit = defineEmits<{
  (e: "apply", id: number): void
  (e: "save"): void
  (e: "remove", id: number): void
  (e: "dismiss"): void
}>()

const useDropdown = computed(() => props.presets.length > props.threshold)
const picked = ref<number | "">("")

function onPick() {
  if (picked.value !== "") emit("apply", picked.value)
}
function removePicked() {
  if (picked.value !== "") {
    emit("remove", picked.value)
    picked.value = ""
  }
}
const hasBanner = computed(() => props.fullyInvalid || (props.warnings?.length ?? 0) > 0)
</script>

<template>
  <div>
    <div class="flex items-center justify-between gap-2">
      <h3 class="text-sm font-semibold text-gray-700">快捷选择</h3>
      <button
        type="button"
        :disabled="!canSave"
        @click="emit('save')"
        class="inline-flex items-center gap-1 rounded-md border border-blue-600 px-2.5 py-1 text-xs font-medium text-blue-600 transition hover:bg-blue-50 disabled:cursor-not-allowed disabled:border-gray-300 disabled:text-gray-300 disabled:hover:bg-transparent"
      >
        保存当前
      </button>
    </div>

    <p v-if="loadError" class="mt-2 rounded-md bg-amber-50 px-3 py-2 text-xs text-amber-700">
      {{ loadError }}
    </p>

    <p v-else-if="presets.length === 0" class="mt-2 text-xs text-gray-400">
      暂无保存的快捷选择。配置好条件后点「保存当前」。
    </p>

    <!-- Dropdown mode for long lists -->
    <div v-else-if="useDropdown" class="mt-2 flex items-center gap-2">
      <select
        v-model="picked"
        @change="onPick"
        class="flex-1 rounded-md border border-gray-300 px-2 py-1.5 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
      >
        <option value="">选择快捷选择…</option>
        <option v-for="p in presets" :key="p.id" :value="p.id">{{ p.name }}</option>
      </select>
      <button
        type="button"
        :disabled="picked === ''"
        @click="removePicked"
        class="rounded-md border border-gray-300 px-2.5 py-1.5 text-xs text-gray-500 transition hover:border-red-300 hover:text-red-600 disabled:cursor-not-allowed disabled:opacity-50"
      >
        删除
      </button>
    </div>

    <!-- Chip mode -->
    <div v-else class="mt-2 flex flex-wrap gap-2">
      <span
        v-for="p in presets"
        :key="p.id"
        class="inline-flex items-center gap-1 rounded-full border border-gray-300 bg-gray-50 py-1 pl-3 pr-1 text-xs text-gray-700"
      >
        <button type="button" class="font-medium hover:text-blue-600" @click="emit('apply', p.id)">
          {{ p.name }}
        </button>
        <button
          type="button"
          class="flex h-4 w-4 items-center justify-center rounded-full text-gray-400 hover:bg-red-100 hover:text-red-600"
          title="删除"
          @click="emit('remove', p.id)"
        >
          <svg class="h-3 w-3" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
          </svg>
        </button>
      </span>
    </div>

    <!-- Graceful-degradation banner from apply() -->
    <div
      v-if="hasBanner"
      class="mt-2 rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-700"
    >
      <div class="flex items-start justify-between gap-2">
        <div>
          <p v-if="fullyInvalid" class="font-medium">该快捷选择的条件已全部失效，已清空筛选条件。</p>
          <ul class="list-disc space-y-0.5 pl-4" :class="{ 'mt-1': fullyInvalid }">
            <li v-for="(w, i) in warnings" :key="i">{{ w }}</li>
          </ul>
        </div>
        <button
          type="button"
          class="shrink-0 rounded p-0.5 text-amber-500 hover:bg-amber-100 hover:text-amber-700"
          @click="emit('dismiss')"
        >
          <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M6 6l12 12M6 18L18 6" />
          </svg>
        </button>
      </div>
    </div>
  </div>
</template>
