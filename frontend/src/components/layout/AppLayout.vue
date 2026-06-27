<script setup lang="ts">
import AppSidebar from "./AppSidebar.vue"
</script>

<template>
  <!-- height from --app-height (JS-measured visible height, see
       utils/appHeight.ts), NOT h-screen/h-dvh: 100vh — and 100dvh on some
       in-app WebViews — counts the mobile address bar + system nav bar, so the
       shell's bottom slice sits behind them and bottom buttons get buried. The
       100dvh fallback only covers the first paint before JS runs. -->
  <div class="flex bg-gray-50" :style="{ height: 'var(--app-height, 100dvh)' }">
    <AppSidebar />
    <main class="flex-1 overflow-y-auto p-4 md:p-6">
      <slot />
    </main>
  </div>
</template>
