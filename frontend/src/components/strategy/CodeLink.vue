<script setup lang="ts">
import { computed } from "vue"
import { useRouter } from "vue-router"
import { useChartOverlay } from "../../composables/useChartOverlay"
import { chartRoute } from "../../utils/chartRoute"

// A code and/or its name: a click opens its K-line chart over the page (closed with ✕ / Esc);
// ctrl/cmd/middle-click still opens the chart page in a new tab.
const props = withDefaults(
  defineProps<{
    code: string
    name?: string
    type?: string
    market?: string | null
    part?: "both" | "code" | "name"
  }>(),
  { name: "", type: undefined, market: null, part: "both" },
)
const router = useRouter()
const { openChart } = useChartOverlay()
const href = computed(
  () => router.resolve(chartRoute(props.code, { type: props.type, name: props.name, market: props.market })).href,
)

function onClick(event: MouseEvent): void {
  if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
  event.preventDefault()
  openChart({ code: props.code, name: props.name, type: props.type, market: props.market })
}
</script>

<template>
  <a :href="href" class="text-inherit no-underline hover:text-blue-700 hover:underline" title="查看行情" @click="onClick">
    <span v-if="part !== 'name'" class="font-mono">{{ code }}</span>
    <template v-if="part === 'both' && name">&#32;</template>
    <template v-if="part !== 'code'">{{ name }}</template>
  </a>
</template>
