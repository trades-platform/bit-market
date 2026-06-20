import { createRouter, createWebHistory, type RouteRecordRaw } from "vue-router"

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
    component: { render: () => null },
    beforeEnter: () => {
      const token = localStorage.getItem("access_token")
      return token ? { name: "dashboard" } : { name: "login" }
    },
  },
  {
    path: "/dashboard",
    name: "dashboard",
    component: () => import("../views/DashboardView.vue"),
  },
  {
    path: "/etf",
    name: "etf",
    component: () => import("../views/EtfView.vue"),
  },
  {
    path: "/stock",
    name: "stock",
    component: () => import("../views/StockView.vue"),
  },
  // Backward-compatible redirects from the former per-market routes.
  { path: "/stock/cn", redirect: { name: "stock" } },
  { path: "/stock/hk", redirect: { name: "stock" } },
  { path: "/stock/us", redirect: { name: "stock" } },
  {
    path: "/sectors",
    name: "sectors",
    component: () => import("../views/SectorView.vue"),
  },
  {
    path: "/kline",
    name: "kline",
    component: () => import("../views/KlineView.vue"),
  },
  {
    path: "/futures",
    name: "futures",
    component: () => import("../views/FuturesView.vue"),
  },
  {
    path: "/trend",
    name: "trend",
    component: () => import("../views/TrendView.vue"),
  },
  {
    path: "/ai-chat",
    name: "ai-chat",
    component: () => import("../views/AiChatView.vue"),
  },
  {
    path: "/admin",
    component: () => import("../views/AdminView.vue"),
    children: [
      {
        path: "",
        redirect: { name: "admin-instruments" },
      },
      {
        path: "instruments",
        name: "admin-instruments",
        component: () => import("../views/AdminInstrumentView.vue"),
      },
      {
        path: "llm-providers",
        name: "admin-llm-providers",
        component: () => import("../views/AdminLlmProviderView.vue"),
      },
      {
        path: "scheduled-jobs",
        name: "admin-scheduled-jobs",
        component: () => import("../views/AdminScheduledJobView.vue"),
      },
      {
        path: "tokens",
        name: "admin-tokens",
        component: () => import("../views/AdminTokenView.vue"),
      },
      {
        // Futures sync now lives under the 期货 sub-tab of 标的管理.
        path: "futures-sync",
        redirect: { name: "admin-instruments" },
      },
      {
        // Backward-compatible redirect from the former ETF-only admin route.
        path: "etf",
        redirect: { name: "admin-instruments" },
      },
    ],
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

function isTokenExpired(token: string): boolean {
  try {
    const payload = JSON.parse(atob(token.split(".")[1]))
    return payload.exp * 1000 < Date.now()
  } catch {
    return true
  }
}

router.beforeEach((to) => {
  if (to.name === "login") {
    const token = localStorage.getItem("access_token")
    if (token && !isTokenExpired(token)) return { name: "dashboard" }
    return
  }

  if (to.meta.public) return

  const token = localStorage.getItem("access_token")
  if (!token || isTokenExpired(token)) {
    localStorage.removeItem("access_token")
    return { name: "login", query: { redirect: to.fullPath } }
  }
})

export default router
