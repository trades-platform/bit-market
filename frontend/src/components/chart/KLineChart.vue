<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from "vue"
import type { ChartPayload, ChartRenderer, VisibleRange } from "./types"
import { createLightweightRenderer } from "./renderers/lightweightRenderer"

const props = withDefaults(defineProps<{
  payload: ChartPayload | null
  height?: string
  /** RS pane picker data; forwarded to the renderer (arrives after mount). */
  rsCatalogue?: { options: { code: string; name: string }[]; persistedDefault: string | null }
}>(), {
  height: "480px",
})
const emit = defineEmits<{
  visibleRangeChange: [range: VisibleRange]
  /** The user picked a benchmark in the pane's picker (temporary switch). */
  rsBenchmarkChange: [code: string]
  /** The user pressed the pane's save action for the shown benchmark. */
  rsDefaultSet: [code: string]
}>()

const container = ref<HTMLElement | null>(null)

let renderer: ChartRenderer | null = null
let observer: ResizeObserver | null = null

function buildRenderer(): ChartRenderer | null {
  if (!container.value) return null
  const instance = createLightweightRenderer(container.value)
  instance.onVisibleRangeChange((range) => emit("visibleRangeChange", range))
  return instance
}

function renderCurrent(): void {
  if (renderer && props.payload) renderer.render(props.payload)
}

// The renderer's native picker controls dispatch bubbling CustomEvents on
// the chart container; bridge them into Vue emits.
function onPickerChange(e: Event): void {
  emit("rsBenchmarkChange", (e as CustomEvent<string>).detail)
}
function onPickerSave(e: Event): void {
  emit("rsDefaultSet", (e as CustomEvent<string>).detail)
}

onMounted(() => {
  renderer = buildRenderer()
  renderCurrent()
  if (props.rsCatalogue) renderer?.setRsOptions?.(props.rsCatalogue)
  observer = new ResizeObserver(() => renderer?.resize())
  if (container.value) observer.observe(container.value)
  container.value?.addEventListener("rs-benchmark-change", onPickerChange)
  container.value?.addEventListener("rs-default-set", onPickerSave)
})

onBeforeUnmount(() => {
  container.value?.removeEventListener("rs-benchmark-change", onPickerChange)
  container.value?.removeEventListener("rs-default-set", onPickerSave)
  observer?.disconnect()
  renderer?.dispose()
  renderer = null
})

watch(
  () => props.payload,
  () => renderCurrent(),
)

watch(
  () => props.rsCatalogue,
  (catalogue) => {
    if (catalogue) renderer?.setRsOptions?.(catalogue)
  },
  { deep: true },
)

defineExpose({
  highlightRange(from: string, to: string) {
    renderer?.highlightRange(from, to)
  },
})
</script>

<template>
  <div ref="container" class="w-full" :style="{ height: height }"></div>
</template>
