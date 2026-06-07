<script setup lang="ts">
import { computed } from "vue"
import { useRoute } from "vue-router"

interface SubNavItem {
  label: string
  to: string
}

const subNav: SubNavItem[] = [{ label: "ETF 管理", to: "/admin/etf" }]

const route = useRoute()

function isActive(item: SubNavItem): boolean {
  return route.path === item.to || route.path.startsWith(item.to + "/")
}

const activeLabel = computed(() => subNav.find((item) => isActive(item))?.label ?? "")
</script>

<template>
  <div>
    <h1 class="text-2xl font-bold text-gray-900">系统管理</h1>
    <p class="mt-1 text-sm text-gray-500">管理你关注的标的与分组。</p>

    <nav class="mt-4 flex gap-1 border-b border-gray-200">
      <router-link
        v-for="item in subNav"
        :key="item.to"
        :to="item.to"
        :class="[
          '-mb-px border-b-2 px-4 py-2 text-sm no-underline transition-colors',
          isActive(item)
            ? 'border-blue-600 text-blue-700 font-medium'
            : 'border-transparent text-gray-600 hover:text-gray-900',
        ]"
      >
        {{ item.label }}
      </router-link>
    </nav>

    <section class="mt-6" :aria-label="activeLabel">
      <router-view />
    </section>
  </div>
</template>
