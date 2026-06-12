<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from "vue"
import type { ChartEngine, ChartPayload, ChartRenderer, VisibleRange } from "./types"
import { createEchartsRenderer } from "./renderers/echartsRenderer"
import { createLightweightRenderer } from "./renderers/lightweightRenderer"

const props = withDefaults(defineProps<{
  payload: ChartPayload | null
  height?: string
}>(), {
  height: "480px",
})
const engine = defineModel<ChartEngine>("engine", { default: "echarts" })
const emit = defineEmits<{ visibleRangeChange: [range: VisibleRange] }>()

const container = ref<HTMLElement | null>(null)

let renderer: ChartRenderer | null = null
let observer: ResizeObserver | null = null

function buildRenderer(): ChartRenderer | null {
  if (!container.value) return null
  const factory =
    engine.value === "echarts" ? createEchartsRenderer : createLightweightRenderer
  const instance = factory(container.value)
  instance.onVisibleRangeChange((range) => emit("visibleRangeChange", range))
  return instance
}

function renderCurrent(): void {
  if (renderer && props.payload) renderer.render(props.payload)
}

function recreate(): void {
  renderer?.dispose()
  renderer = buildRenderer()
  renderCurrent()
}

onMounted(() => {
  renderer = buildRenderer()
  renderCurrent()
  observer = new ResizeObserver(() => renderer?.resize())
  if (container.value) observer.observe(container.value)
})

onBeforeUnmount(() => {
  observer?.disconnect()
  renderer?.dispose()
  renderer = null
})

watch(engine, recreate)
watch(
  () => props.payload,
  () => renderCurrent(),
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
