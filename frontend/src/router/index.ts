import { createRouter, createWebHistory, type RouteRecordRaw } from "vue-router"
import { legacyStrategyRedirect } from "../utils/strategyRoutes"

const routes: RouteRecordRaw[] = [
  {
    path: "/login",
    name: "login",
    component: () => import("../views/LoginView.vue"),
    meta: { public: true, title: "登录" },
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
    meta: { title: "仪表盘" },
  },
  {
    path: "/etf",
    name: "etf",
    component: () => import("../views/EtfView.vue"),
    meta: { title: "ETF" },
  },
  {
    path: "/stock",
    name: "stock",
    component: () => import("../views/StockView.vue"),
    meta: { title: "股票" },
  },
  // Backward-compatible redirects from the former per-market routes.
  { path: "/stock/cn", redirect: { name: "stock" } },
  { path: "/stock/hk", redirect: { name: "stock" } },
  { path: "/stock/us", redirect: { name: "stock" } },
  {
    path: "/sectors",
    name: "sectors",
    component: () => import("../views/SectorView.vue"),
    meta: { title: "板块" },
  },
  {
    path: "/futures",
    name: "futures",
    component: () => import("../views/FuturesView.vue"),
    meta: { title: "期货" },
  },
  {
    path: "/screening",
    name: "screening",
    component: () => import("../views/ScreeningView.vue"),
    meta: { title: "筛选" },
  },
  {
    // Backward-compatible redirect from the former trend-only screening route.
    path: "/trend",
    redirect: { name: "screening", query: { strategy: "trend" } },
  },
  {
    path: "/ai-chat",
    name: "ai-chat",
    component: () => import("../views/AiChatView.vue"),
    meta: { title: "AI 对话" },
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
        meta: { title: "标的管理" },
      },
      {
        path: "llm-providers",
        name: "admin-llm-providers",
        component: () => import("../views/AdminLlmProviderView.vue"),
        meta: { title: "LLM 配置" },
      },
      {
        path: "scheduled-jobs",
        name: "admin-scheduled-jobs",
        component: () => import("../views/AdminScheduledJobView.vue"),
        meta: { title: "定时任务" },
      },
      {
        path: "strategies",
        name: "admin-strategies",
        component: () => import("../views/AdminStrategyView.vue"),
        meta: { title: "策略" },
        // Backward-compatible redirect: `?id=N` used to select a strategy on this page.
        beforeEnter: legacyStrategyRedirect,
      },
      {
        path: "strategies/:id",
        name: "admin-strategy-detail",
        component: () => import("../views/AdminStrategyDetailView.vue"),
        meta: { title: "策略详情" },
      },
      {
        path: "alerts",
        name: "admin-alerts",
        component: () => import("../views/AdminAlertView.vue"),
        meta: { title: "告警记录" },
      },
      {
        path: "email-settings",
        name: "admin-email-settings",
        component: () => import("../views/AdminEmailConfigView.vue"),
        meta: { title: "邮件通知" },
      },
      {
        path: "tokens",
        name: "admin-tokens",
        component: () => import("../views/AdminTokenView.vue"),
        meta: { title: "访问令牌" },
      },
      {
        path: "trend-insight",
        name: "admin-trend-insight",
        component: () => import("../views/AdminTrendInsightView.vue"),
        meta: { title: "趋势小结" },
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
    path: "/chart/:code",
    name: "chart",
    component: () => import("../views/ChartView.vue"),
    meta: { title: "行情" },
  },
  {
    path: "/:pathMatch(.*)*",
    name: "not-found",
    component: () => import("../views/NotFoundView.vue"),
    meta: { public: true, title: "页面未找到" },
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

router.afterEach((to) => {
  const title = to.meta.title as string | undefined
  document.title = title ?? "Bit Market"
})

export default router
