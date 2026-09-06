<script setup lang="ts">
import AppLayout from "./components/layout/AppLayout.vue"
import { useChartPrefsStore } from "./stores/chartPrefs"

// Instantiate the preferences store at app boot so its server sync (and
// the one-time adoption of pre-sync local preferences) runs on session
// start, not only when the first chart happens to open.
const chartPrefs = useChartPrefsStore()
void chartPrefs.sync()
</script>

<template>
  <AppLayout>
    <RouterView />
  </AppLayout>
</template>
