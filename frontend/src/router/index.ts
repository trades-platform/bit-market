import { createRouter, createWebHistory, type RouteRecordRaw } from "vue-router"

const publicRoutes = new Set(["login", "not-found"])

const routes: RouteRecordRaw[] = [
  {
    path: "/login",
    name: "login",
    component: () => import("../views/LoginView.vue"),
    meta: { public: true },
  },
  {
    path: "/",
    name: "home",
    component: () => import("../views/HomeView.vue"),
  },
  {
    path: "/dashboard",
    name: "dashboard",
    component: () => import("../views/DashboardView.vue"),
  },
  {
    path: "/:pathMatch(.*)*",
    name: "not-found",
    component: () => import("../views/NotFoundView.vue"),
    meta: { public: true },
  },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
})

router.beforeEach((to) => {
  const token = localStorage.getItem("access_token")
  const isAuthenticated = !!token

  if (!to.meta.public && !isAuthenticated) {
    return { name: "login", query: { redirect: to.fullPath } }
  }

  if (to.name === "login" && isAuthenticated) {
    return { name: "dashboard" }
  }
})

export default router
