<script setup lang="ts">
import { computed } from "vue"
import { useRoute } from "vue-router"

interface SubNavItem {
  label: string
  to: string
}

const subNav: SubNavItem[] = [
  { label: "标的管理", to: "/admin/instruments" },
  { label: "AI 配置", to: "/admin/llm-providers" },
  { label: "定时任务", to: "/admin/scheduled-jobs" },
  { label: "策略", to: "/admin/strategies" },
  { label: "趋势小结", to: "/admin/trend-insight" },
  { label: "告警记录", to: "/admin/alerts" },
  { label: "邮件通知", to: "/admin/email-settings" },
  { label: "访问令牌", to: "/admin/tokens" },
]

const route = useRoute()

function isActive(item: SubNavItem): boolean {
  return route.path === item.to || route.path.startsWith(item.to + "/")
}

const activeLabel = computed(() => subNav.find((item) => isActive(item))?.label ?? "")
</script>

<template>
  <div>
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
