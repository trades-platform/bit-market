<script setup lang="ts">
import { ref, onMounted } from "vue"
import { useAuthStore } from "../stores/auth"
import { getHealth } from "../api/health"
import { mockIndices, mockTopGainers, mockTopLosers } from "../mock/market"
import IndexSummaryCard from "../components/dashboard/IndexSummaryCard.vue"
import TopMoversList from "../components/dashboard/TopMoversList.vue"
import WatchlistPlaceholder from "../components/dashboard/WatchlistPlaceholder.vue"

const authStore = useAuthStore()
const backendStatus = ref<"ok" | "error" | "checking">("checking")

onMounted(async () => {
  try {
    const res = await getHealth()
    backendStatus.value = res.status === "ok" ? "ok" : "error"
  } catch {
    backendStatus.value = "error"
  }
})
</script>

<template>
  <div class="space-y-6">
    <div class="flex items-center justify-between">
      <div>
        <h1 class="text-2xl font-bold text-gray-900">Dashboard</h1>
        <p class="mt-1 text-sm text-gray-500">欢迎回来，{{ authStore.username }}</p>
      </div>
      <span
        v-if="backendStatus === 'error'"
        class="rounded-full bg-red-50 px-3 py-1 text-xs font-medium text-red-600"
      >
        后端连接异常
      </span>
    </div>

    <section>
      <h2 class="mb-3 text-sm font-semibold text-gray-700">指数概览</h2>
      <div class="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-4">
        <IndexSummaryCard v-for="idx in mockIndices" :key="idx.name" :index="idx" />
      </div>
    </section>

    <section class="grid grid-cols-1 gap-6 lg:grid-cols-2">
      <TopMoversList title="涨幅排行" :stocks="mockTopGainers" />
      <TopMoversList title="跌幅排行" :stocks="mockTopLosers" />
    </section>

    <section>
      <WatchlistPlaceholder />
    </section>
  </div>
</template>
