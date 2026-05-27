<script setup lang="ts">
import { ref, onMounted } from "vue"
import { getHealth } from "../api/health"

const backendStatus = ref<string>("checking...")
const statusColor = ref("text-gray-500")

onMounted(async () => {
  try {
    const res = await getHealth()
    backendStatus.value = res.status
    statusColor.value = "text-green-600"
  } catch {
    backendStatus.value = "unavailable"
    statusColor.value = "text-red-600"
  }
})
</script>

<template>
  <div class="flex flex-col items-center justify-center gap-6 py-20">
    <h1 class="text-4xl font-bold text-gray-900">Welcome to Bit Market</h1>
    <p class="text-lg text-gray-600">Trading and market data platform</p>
    <div class="mt-4 rounded-lg border border-gray-200 px-6 py-3">
      <span class="text-gray-700">Backend status: </span>
      <span :class="['font-semibold', statusColor]">{{ backendStatus }}</span>
    </div>
  </div>
</template>
