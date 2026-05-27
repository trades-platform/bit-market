<script setup lang="ts">
import { RouterLink, useRouter } from "vue-router"
import { useAuthStore } from "../../stores/auth"

const router = useRouter()
const authStore = useAuthStore()

function handleLogout() {
  authStore.logout()
  router.push("/login")
}
</script>

<template>
  <header class="flex items-center justify-between border-b border-gray-200 px-6 py-3">
    <RouterLink to="/" class="text-xl font-bold text-gray-900 no-underline">
      Bit Market
    </RouterLink>
    <div v-if="authStore.isAuthenticated" class="flex items-center gap-4">
      <span class="text-sm text-gray-600">{{ authStore.username }}</span>
      <button
        @click="handleLogout"
        class="rounded-md px-3 py-1 text-sm text-gray-600 hover:bg-gray-100"
      >
        Logout
      </button>
    </div>
  </header>
</template>
