<script setup lang="ts">
import { ref, watch, onMounted, onBeforeUnmount } from "vue"

// One cell of the batch image wall. It is purely presentational: it reports when
// it scrolls into view (IntersectionObserver) so the parent can coalesce visible
// cells into batched render requests, and receives its PNG (a data URI) back as
// a prop. The parent bumps `version` whenever the shared indicator config or
// interval changes, prompting a re-request.
const props = defineProps<{
  code: string
  name: string
  src?: string
  failed?: boolean
  version: number
}>()

const emit = defineEmits<{ visible: [code: string]; open: [] }>()

const root = ref<HTMLElement | null>(null)
const visible = ref(false)
let observer: IntersectionObserver | null = null

onMounted(() => {
  observer = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting && !visible.value) {
          visible.value = true
          emit("visible", props.code)
        }
      }
    },
    { rootMargin: "200px" },
  )
  if (root.value) observer.observe(root.value)
})

onBeforeUnmount(() => observer?.disconnect())

// Re-request once visible when the shared config / interval changes.
watch(
  () => props.version,
  () => {
    if (visible.value) emit("visible", props.code)
  },
)
</script>

<template>
  <button
    ref="root"
    type="button"
    class="group flex flex-col overflow-hidden rounded-lg border border-gray-200 bg-white text-left transition hover:border-blue-400 hover:shadow"
    @click="emit('open')"
  >
    <div class="flex items-baseline gap-2 border-b border-gray-100 px-3 py-1.5">
      <span class="text-sm font-medium text-gray-800 group-hover:text-blue-600">{{ name }}</span>
      <span class="font-mono text-xs text-gray-400">{{ code }}</span>
    </div>
    <div class="relative flex aspect-[3/2] w-full items-center justify-center bg-gray-50">
      <img v-if="src" :src="src" :alt="`${name} K线`" class="h-full w-full object-contain" />
      <span v-else-if="failed" class="text-xs text-red-500">加载失败</span>
      <span v-else-if="visible" class="text-xs text-gray-400">加载中…</span>
      <span v-else class="text-xs text-gray-300">滚动加载…</span>
    </div>
  </button>
</template>
