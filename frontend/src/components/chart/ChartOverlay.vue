<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from "vue"
import type { InstrumentType } from "../../api/instruments"
import { useChartOverlay } from "../../composables/useChartOverlay"
import { futuresMarket } from "../../utils/futures"
import ConstituentDialog from "./ConstituentDialog.vue"
import KlineModal from "./KlineModal.vue"

// Hosts the K-line chart opened by `useChartOverlay().openChart` over the current page.
const { target, closeChart } = useChartOverlay()
const constituentsOpen = ref(false)

const type = computed(() => (target.value?.type || undefined) as InstrumentType | undefined)
const market = computed(() => {
  const t = target.value
  if (!t) return ""
  return t.market || (t.type === "futures" ? futuresMarket(t.code) : "")
})

watch(target, () => (constituentsOpen.value = false))
// The target is app-wide: leaving the page must not reopen the chart on the next visit.
onUnmounted(closeChart)
</script>

<template>
  <template v-if="target">
    <KlineModal
      :symbol="target.code"
      :name="target.name"
      :market="market"
      :type="type"
      :show-constituents="type === 'etf'"
      :overlay-open="constituentsOpen"
      @close="closeChart"
      @constituents="constituentsOpen = true"
    />
    <ConstituentDialog
      v-if="constituentsOpen"
      :code="target.code"
      :name="target.name ?? ''"
      @close="constituentsOpen = false"
    />
  </template>
</template>
