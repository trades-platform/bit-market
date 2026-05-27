<script setup lang="ts">
import { ref } from "vue"
import { useRouter, useRoute } from "vue-router"
import { useAuthStore } from "../stores/auth"

const router = useRouter()
const route = useRoute()
const authStore = useAuthStore()

const username = ref("")
const password = ref("")
const usernameError = ref("")
const passwordError = ref("")
const serverError = ref("")
const loading = ref(false)

async function handleLogin() {
  usernameError.value = ""
  passwordError.value = ""
  serverError.value = ""

  if (!username.value.trim()) {
    usernameError.value = "Username is required"
  }
  if (!password.value) {
    passwordError.value = "Password is required"
  }
  if (usernameError.value || passwordError.value) return

  loading.value = true
  try {
    await authStore.login(username.value, password.value)
    const raw = (route.query.redirect as string) || "/dashboard"
    const redirect = raw.startsWith("/") && !raw.startsWith("//") ? raw : "/dashboard"
    await router.push(redirect)
  } catch (e: unknown) {
    if (e && typeof e === "object" && "response" in e) {
      serverError.value = "Invalid username or password"
    }
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div class="flex min-h-screen items-center justify-center bg-gray-50">
    <div class="mx-4 w-full max-w-sm rounded-lg border border-gray-200 bg-white p-6 shadow-sm sm:p-8">
      <h1 class="mb-6 text-center text-2xl font-bold text-gray-900">Bit Market</h1>

      <div v-if="serverError" class="mb-4 rounded bg-red-50 px-4 py-2 text-sm text-red-700">
        {{ serverError }}
      </div>

      <form @submit.prevent="handleLogin" class="space-y-4">
        <div>
          <label for="username" class="block text-sm font-medium text-gray-700">Username</label>
          <input
            id="username"
            v-model="username"
            type="text"
            autocomplete="username"
            class="mt-1 block w-full rounded-md border border-gray-300 px-3 py-2 text-sm shadow-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500 focus:outline-none"
          />
          <p v-if="usernameError" class="mt-1 text-sm text-red-600">{{ usernameError }}</p>
        </div>

        <div>
          <label for="password" class="block text-sm font-medium text-gray-700">Password</label>
          <input
            id="password"
            v-model="password"
            type="password"
            autocomplete="current-password"
            class="mt-1 block w-full rounded-md border border-gray-300 px-3 py-2 text-sm shadow-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500 focus:outline-none"
          />
          <p v-if="passwordError" class="mt-1 text-sm text-red-600">{{ passwordError }}</p>
        </div>

        <button
          type="submit"
          :disabled="loading"
          class="w-full rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {{ loading ? "Signing in..." : "Login" }}
        </button>
      </form>
    </div>
  </div>
</template>
