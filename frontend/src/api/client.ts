import axios from "axios"
import router from "../router"

const client = axios.create({
  baseURL: "/api/v1",
  timeout: 10000,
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
    if (error.response?.status === 401) {
      const requestUrl = error.config?.url ?? ""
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
