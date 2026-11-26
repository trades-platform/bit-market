import axios, { type InternalAxiosRequestConfig } from "axios"
import router from "../router"

interface RetryableRequestConfig extends InternalAxiosRequestConfig {
  _retried?: boolean
}

const client = axios.create({
  baseURL: "/api/v1",
  timeout: 15000,
})

client.interceptors.request.use((config) => {
  const token = localStorage.getItem("access_token")
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  return config
})

client.interceptors.response.use(
  (response) => response,
  async (error) => {
    const config = error.config as RetryableRequestConfig | undefined
    const method = config?.method?.toLowerCase()
    const status = error.response?.status

    // Retry idempotent GET requests once on dropped-SYN / broken-keepalive / gateway timeouts.
    if (
      config &&
      !config._retried &&
      method === "get" &&
      error.code !== "ERR_CANCELED" &&
      !config.signal?.aborted &&
      (!error.response || status === 502 || status === 504)
    ) {
      config._retried = true
      await new Promise((resolve) => setTimeout(resolve, 300))
      return client.request(config)
    }

    if (status === 401) {
      const requestUrl = config?.url ?? ""
      if (requestUrl.includes("/auth/login")) {
        return Promise.reject(error)
      }

      localStorage.removeItem("access_token")
      localStorage.removeItem("refresh_token")
      localStorage.removeItem("username")

      router.push({ name: "login", query: { redirect: window.location.pathname } })
    }
    return Promise.reject(error)
  },
)

export default client
