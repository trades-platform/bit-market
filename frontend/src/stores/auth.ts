import { defineStore } from "pinia"
import { ref, computed } from "vue"
import { loginApi } from "../api/auth"

const ACCESS_TOKEN_KEY = "access_token"
const REFRESH_TOKEN_KEY = "refresh_token"
const USERNAME_KEY = "username"

export const useAuthStore = defineStore("auth", () => {
  const accessToken = ref<string | null>(localStorage.getItem(ACCESS_TOKEN_KEY))
  const refreshToken = ref<string | null>(localStorage.getItem(REFRESH_TOKEN_KEY))
  const username = ref<string | null>(localStorage.getItem(USERNAME_KEY))
  const isAdmin = ref(true)

  const isAuthenticated = computed(() => !!accessToken.value)

  async function login(user: string, password: string) {
    const res = await loginApi(user, password)
    accessToken.value = res.access_token
    refreshToken.value = res.refresh_token
    username.value = user
    localStorage.setItem(ACCESS_TOKEN_KEY, res.access_token)
    localStorage.setItem(REFRESH_TOKEN_KEY, res.refresh_token)
    localStorage.setItem(USERNAME_KEY, user)
  }

  function logout() {
    accessToken.value = null
    refreshToken.value = null
    username.value = null
    isAdmin.value = true
    localStorage.removeItem(ACCESS_TOKEN_KEY)
    localStorage.removeItem(REFRESH_TOKEN_KEY)
    localStorage.removeItem(USERNAME_KEY)
  }

  return { accessToken, refreshToken, username, isAdmin, isAuthenticated, login, logout }
})
