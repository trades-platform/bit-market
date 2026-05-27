import axios from "axios"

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
  (error) => {
    if (error.response?.status === 401) {
      // lazy import to avoid circular dependency
      import("../stores/auth").then(({ useAuthStore }) => {
        const { logout } = useAuthStore()
        logout()
        window.location.href = "/login"
      })
    }
    return Promise.reject(error)
  },
)

export default client
