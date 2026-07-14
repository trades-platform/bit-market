<script setup lang="ts">
import { ref, computed } from "vue"
import { useRoute, useRouter } from "vue-router"
import { useAuthStore } from "../../stores/auth"

interface NavItem {
  label: string
  icon: string
  path?: string
  children?: NavItem[]
  meta?: { requiresAdmin?: boolean }
}

const navItems: NavItem[] = [
  { label: "Dashboard", icon: "home", path: "/dashboard" },
  { label: "ETF", icon: "chart", path: "/etf" },
  { label: "股票", icon: "stock", path: "/stock" },
  { label: "板块", icon: "grid", path: "/sectors" },
  { label: "期货", icon: "trending", path: "/futures" },
  { label: "期权", icon: "option", path: "/options" },
  { label: "筛选", icon: "filter", path: "/screening" },
  { label: "AI 分析", icon: "sparkles", path: "/ai-chat" },
  { label: "系统管理", icon: "settings", path: "/admin", meta: { requiresAdmin: true } },
]

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()

const collapsed = ref(localStorage.getItem("sidebar_collapsed") === "true")
const mobileOpen = ref(false)

function toggleCollapse() {
  collapsed.value = !collapsed.value
  localStorage.setItem("sidebar_collapsed", String(collapsed.value))
}

function toggleMobile() {
  mobileOpen.value = !mobileOpen.value
}

function closeMobile() {
  mobileOpen.value = false
}

function handleLogout() {
  authStore.logout()
  closeMobile()
  router.push("/login")
}

function onNavigate() {
  closeMobile()
}

const expandedParents = ref(new Set<string>())

function toggleExpand(label: string) {
  if (expandedParents.value.has(label)) {
    expandedParents.value.delete(label)
  } else {
    expandedParents.value.add(label)
  }
}

const visibleItems = computed(() =>
  navItems.filter((item) => !item.meta?.requiresAdmin || authStore.isAdmin),
)

function isParentActive(item: NavItem): boolean {
  return !!item.children?.some((child) => route.path === child.path)
}

function isItemActive(item: NavItem): boolean {
  if (!item.path) return false
  return route.path === item.path || route.path.startsWith(item.path + "/")
}

function isChildActive(child: NavItem): boolean {
  return route.path === child.path
}

const iconMap: Record<string, string> = {
  home: "M3 12l2-2m0 0l7-7 7 7M5 10v10a1 1 0 001 1h3m10-11l2 2m-2-2v10a1 1 0 01-1 1h-3m-6 0a1 1 0 001-1v-4a1 1 0 011-1h2a1 1 0 011 1v4a1 1 0 001 1m-6 0h6",
  // ETF: stacked layers (fund basket)
  chart: "M12 2L2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5",
  // 股票: candlestick chart (K-line)
  stock: "M9 4v3M9 13v7M6 7h6v6H6zM15 4v3M15 16v4M12 10h6v6h-6z",
  // 板块: 2x2 grid (sector blocks)
  grid: "M3.75 6A2.25 2.25 0 016 3.75h2.25A2.25 2.25 0 0110.5 6v2.25a2.25 2.25 0 01-2.25 2.25H6a2.25 2.25 0 01-2.25-2.25V6zM3.75 15.75A2.25 2.25 0 016 13.5h2.25a2.25 2.25 0 012.25 2.25V18A2.25 2.25 0 018.25 20.25H6A2.25 2.25 0 013.75 18v-2.25zM13.5 6a2.25 2.25 0 012.25-2.25H18A2.25 2.25 0 0120.25 6v2.25A2.25 2.25 0 0118 10.5h-2.25a2.25 2.25 0 01-2.25-2.25V6zM13.5 15.75a2.25 2.25 0 012.25-2.25H18a2.25 2.25 0 012.25 2.25V18A2.25 2.25 0 0118 20.25h-2.25A2.25 2.25 0 0113.5 18v-2.25z",
  // 期货: up-down arrows (bidirectional)
  trending: "M21 16l-4 4-4-4M17 20V4M3 8l4-4 4 4M7 4v16",
  // 期权: strike ladder (行权价阶梯) — two rails + rungs = option strikes.
  option: "M7 4v16 M17 4v16 M7 8h10 M7 13h10 M7 18h10",
  // 筛选: funnel filter
  filter: "M3 4h18l-7 8v6l-4 2v-8L3 4z",
  sparkles: "M5 3v4M3 5h4M6 17v4m-2-2h4m5-16l2.286 6.857L21 12l-5.714 2.143L13 21l-2.286-6.857L5 12l5.714-2.143L13 3z",
  settings: "M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 002.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 001.066 2.573c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 00-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 00-2.573 1.066c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 00-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 00-1.066-2.573c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 001.066-2.573c-.94-1.543.826-3.31 2.37-2.37.996.608 2.296.07 2.572-1.065z M15 12a3 3 0 11-6 0 3 3 0 016 0z",
}
</script>

<template>
  <!-- Mobile hamburger button (outside sidebar flow, fixed) -->
  <button
    v-if="!mobileOpen"
    class="fixed left-4 top-4 z-30 rounded-md bg-white/80 p-2 shadow-sm backdrop-blur md:hidden"
    @click="toggleMobile"
    aria-label="Toggle menu"
  >
    <svg class="h-5 w-5 text-gray-700" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.5">
      <path stroke-linecap="round" stroke-linejoin="round" d="M3.75 6.75h16.5M3.75 12h16.5m-16.5 5.25h16.5" />
    </svg>
  </button>

  <!-- Mobile backdrop -->
  <div
    v-if="mobileOpen"
    class="fixed inset-0 z-40 bg-black/30 md:hidden"
    @click="closeMobile"
  />

  <!-- Sidebar -->
  <aside
    :class="[
      'z-40 flex flex-col border-r border-gray-200 bg-white transition-transform duration-200',
      // Desktop/tablet: inline sidebar
      'max-md:fixed max-md:inset-y-0 max-md:left-0',
      // Closed: pointer-events-none so the off-screen / sliding-out drawer can't
      // swallow taps meant for the hamburger button or page content beneath it.
      mobileOpen
        ? 'max-md:translate-x-0 max-md:pointer-events-auto'
        : 'max-md:-translate-x-full max-md:pointer-events-none',
      collapsed ? 'w-16' : 'w-56',
    ]"
  >
    <!-- Header: Logo + toggle -->
    <div class="flex h-14 items-center justify-between border-b border-gray-200 px-4">
      <router-link to="/dashboard" class="flex items-center gap-2 no-underline" @click="onNavigate">
        <svg class="h-7 w-7 shrink-0 text-blue-600" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
          <path stroke-linecap="round" stroke-linejoin="round" d="M13 7h8m0 0v8m0-8l-8 8-4-4-6 6" />
        </svg>
        <span v-if="!collapsed" class="text-lg font-bold text-gray-900">Bit Market</span>
      </router-link>
      <button
        @click="toggleCollapse"
        class="hidden rounded-md p-1 text-gray-400 hover:bg-gray-100 hover:text-gray-600 md:block"
        :aria-label="collapsed ? 'Expand sidebar' : 'Collapse sidebar'"
      >
        <svg
          :class="['h-4 w-4 transition-transform', collapsed ? 'rotate-180' : '']"
          fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"
        >
          <path stroke-linecap="round" stroke-linejoin="round" d="M15 19l-7-7 7-7" />
        </svg>
      </button>
    </div>

    <!-- Nav items -->
    <nav class="flex-1 overflow-y-auto py-2">
      <ul class="space-y-1">
        <li v-for="item in visibleItems" :key="item.label">
          <router-link
            v-if="item.path"
            :to="item.path"
            @click="onNavigate"
            :class="[
              'flex items-center gap-3 px-4 py-2 text-sm no-underline transition-colors',
              isItemActive(item)
                ? 'bg-blue-50 text-blue-700 font-medium'
                : 'text-gray-700 hover:bg-gray-50',
            ]"
            :title="collapsed ? item.label : undefined"
          >
            <svg class="h-5 w-5 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.5">
              <path stroke-linecap="round" stroke-linejoin="round" :d="iconMap[item.icon]" />
            </svg>
            <span v-if="!collapsed">{{ item.label }}</span>
          </router-link>

          <template v-else>
            <button
              @click="toggleExpand(item.label)"
              :class="[
                'flex w-full items-center gap-3 px-4 py-2 text-sm transition-colors',
                isParentActive(item)
                  ? 'bg-blue-50 text-blue-700 font-medium'
                  : 'text-gray-700 hover:bg-gray-50',
              ]"
              :title="collapsed ? item.label : undefined"
            >
              <svg class="h-5 w-5 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.5">
                <path stroke-linecap="round" stroke-linejoin="round" :d="iconMap[item.icon]" />
              </svg>
              <span v-if="!collapsed" class="flex-1 text-left">{{ item.label }}</span>
              <svg
                v-if="!collapsed"
                :class="[
                  'h-4 w-4 transition-transform',
                  expandedParents.has(item.label) || isParentActive(item) ? 'rotate-90' : '',
                ]"
                fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"
              >
                <path stroke-linecap="round" stroke-linejoin="round" d="M9 5l7 7-7 7" />
              </svg>
            </button>
            <ul
              v-if="!collapsed && (expandedParents.has(item.label) || isParentActive(item))"
              class="mt-1 space-y-1 border-l border-gray-100 ml-8 pl-2"
            >
              <li v-for="child in item.children" :key="child.path">
                <router-link
                  :to="child.path!"
                  @click="onNavigate"
                  :class="[
                    'block px-3 py-1.5 text-sm no-underline transition-colors',
                    isChildActive(child)
                      ? 'text-blue-700 font-medium'
                      : 'text-gray-600 hover:text-gray-900',
                  ]"
                >
                  {{ child.label }}
                </router-link>
              </li>
            </ul>
          </template>
        </li>
      </ul>
    </nav>

    <!-- Footer: User info + logout -->
    <div class="border-t border-gray-200 p-3">
      <div class="flex items-center gap-3">
        <button
          @click="handleLogout"
          :class="[
            'flex items-center gap-2 rounded-md text-sm text-gray-600 hover:bg-gray-100 hover:text-gray-900',
            collapsed ? 'p-2' : 'px-2 py-1.5',
          ]"
          :title="collapsed ? '退出' : undefined"
        >
          <svg class="h-5 w-5 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.5">
            <path stroke-linecap="round" stroke-linejoin="round" d="M15.75 9V5.25A2.25 2.25 0 0013.5 3h-6a2.25 2.25 0 00-2.25 2.25v13.5A2.25 2.25 0 007.5 21h6a2.25 2.25 0 002.25-2.25V15m3 0l3-3m0 0l-3-3m3 3H9" />
          </svg>
          <span v-if="!collapsed">{{ authStore.username }} · 退出</span>
        </button>
      </div>
    </div>
  </aside>
</template>
