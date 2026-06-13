<script setup lang="ts">
import { ref, watch, onMounted, onBeforeUnmount } from "vue"
import { klineImageObjectUrl } from "../../api/kline"
import type { IndicatorConfig } from "./types"

// One cell of the batch image wall. It renders the static PNG for a single
// instrument and only fetches once it scrolls into view (IntersectionObserver),
// so a wall of dozens of codes stays light. The parent bumps `version` whenever
// the shared indicator config or interval changes, prompting a reload.
const props = defineProps<{
  code: string
  name: string
  market?: string
  config: IndicatorConfig
  interval: string
  start: string
  version: number
}>()

const emit = defineEmits<{ open: [] }>()

const root = ref<HTMLElement | null>(null)
const src = ref<string>("")
const loading = ref(false)
const error = ref(false)
const visible = ref(false)
let observer: IntersectionObserver | null = null
// Monotonic request id so overlapping reloads (rapid interval/indicator changes)
// can't leak object URLs or let a stale response overwrite a newer image.
let reqId = 0

function revoke() {
  if (src.value) {
    URL.revokeObjectURL(src.value)
    src.value = ""
  }
}

async function load() {
  const myId = ++reqId
  loading.value = true
  error.value = false
  try {
    const url = await klineImageObjectUrl(
      props.code,
      props.config,
      props.interval,
      props.start,
      props.market,
    )
    if (myId !== reqId) {
      // A newer load started while this one was in flight; discard this result.
      URL.revokeObjectURL(url)
      return
    }
    revoke()
    src.value = url
  } catch {
    if (myId === reqId) error.value = true
  } finally {
    if (myId === reqId) loading.value = false
  }
}

onMounted(() => {
  observer = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting && !visible.value) {
          visible.value = true
          load()
        }
      }
    },
    { rootMargin: "200px" },
  )
  if (root.value) observer.observe(root.value)
})

onBeforeUnmount(() => {
  observer?.disconnect()
  revoke()
})

// Reload visible cells when the shared config / interval changes.
watch(
  () => props.version,
  () => {
    if (visible.value) load()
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
      <span v-if="loading" class="text-xs text-gray-400">加载中…</span>
      <span v-else-if="error" class="text-xs text-red-500">加载失败</span>
      <span v-else-if="!visible" class="text-xs text-gray-300">滚动加载…</span>
      <img v-else-if="src" :src="src" :alt="`${name} K线`" class="h-full w-full object-contain" />
    </div>
  </button>
</template>
