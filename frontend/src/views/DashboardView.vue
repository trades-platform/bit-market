<script setup lang="ts">
import { useAuthStore } from "../stores/auth"

const authStore = useAuthStore()
</script>

<template>
  <div class="flex flex-col items-center justify-center gap-6 py-20">
    <h1 class="text-4xl font-bold text-gray-900">Dashboard</h1>
    <p class="text-lg text-gray-600">Welcome back, {{ authStore.username }}</p>
    <div class="rounded-lg border border-gray-200 px-6 py-4 text-gray-700">
      Your trading dashboard will appear here.
    </div>
  </div>
</template>
