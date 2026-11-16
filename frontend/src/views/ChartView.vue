<script setup lang="ts">
import { computed, ref, watchEffect } from "vue"
import { useRoute, useRouter } from "vue-router"
import type { InstrumentType } from "../api/instruments"
import ConstituentDialog from "../components/chart/ConstituentDialog.vue"
import KlineModal from "../components/chart/KlineModal.vue"

// One instrument's K-line chart as a page of its own, so tables can link to it by URL.
const route = useRoute()
const router = useRouter()

function queryText(key: string): string {
  const value = route.query[key]
  return typeof value === "string" ? value : ""
}

const code = computed(() => String(route.params.code ?? ""))
const name = computed(() => queryText("name"))
const market = computed(() => queryText("market"))
const type = computed(() => (queryText("type") || undefined) as InstrumentType | undefined)
const constituentsOpen = ref(false)

watchEffect(
  () => {
    document.title = name.value ? `${name.value} ${code.value} · 行情` : `${code.value} · 行情`
  },
  { flush: "post" },
)

function close(): void {
  if (window.history.state?.back) {
    router.back()
    return
  }
  // Opened in its own tab: close it when the browser allows, else go home.
  window.close()
  void router.replace({ name: "home" })
}
</script>

<template>
  <KlineModal
    :symbol="code"
    :name="name"
    :market="market"
    :type="type"
    :show-constituents="type === 'etf'"
    :overlay-open="constituentsOpen"
    @close="close"
    @constituents="constituentsOpen = true"
  />
  <ConstituentDialog v-if="constituentsOpen" :code="code" :name="name" @close="constituentsOpen = false" />
</template>
