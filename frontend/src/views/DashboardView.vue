<script setup lang="ts">
import { ref, onMounted } from "vue"
import { fetchQuote, type QuoteSnapshot } from "../api/quote"
import { mockTopGainers, mockTopLosers } from "../mock/market"
import IndexSummaryCard from "../components/dashboard/IndexSummaryCard.vue"
import TopMoversList from "../components/dashboard/TopMoversList.vue"
import WatchlistPlaceholder from "../components/dashboard/WatchlistPlaceholder.vue"

// Real A-share indices served by core-data via the ``cn_index`` domain. The
// backend omits any code it can't resolve, so cards render "暂无数据" for those.
const INDEX_CARDS = [
  { code: "000001", label: "上证综指" },
  { code: "399001", label: "深证成指" },
  { code: "000300", label: "沪深300" },
  { code: "399006", label: "创业板指" },
  { code: "000688", label: "科创50" },
] as const

const quotes = ref<Record<string, QuoteSnapshot>>({})
const indicesLoading = ref(true)

onMounted(async () => {
  try {
    const res = await fetchQuote(
      INDEX_CARDS.map((i) => i.code),
      "cn_index",
    )
    quotes.value = res.quotes
  } catch {
    // Leave quotes empty; each card renders its "暂无数据" fallback.
  } finally {
    indicesLoading.value = false
  }
})
</script>

<template>
  <div class="space-y-6">
    <section>
      <h2 class="mb-3 text-sm font-semibold text-gray-700">指数概览</h2>
      <div class="grid grid-cols-2 gap-3 md:grid-cols-3 md:gap-4 lg:grid-cols-5">
        <IndexSummaryCard
          v-for="idx in INDEX_CARDS"
          :key="idx.code"
          class="last:col-span-2 md:last:col-span-1"
          :label="idx.label"
          :snapshot="quotes[idx.code] ?? null"
          :loading="indicesLoading"
        />
      </div>
    </section>

    <section class="grid grid-cols-1 gap-6 lg:grid-cols-2">
      <TopMoversList title="涨幅排行" :stocks="mockTopGainers" />
      <TopMoversList title="跌幅排行" :stocks="mockTopLosers" />
    </section>

    <section>
      <WatchlistPlaceholder />
    </section>
  </div>
</template>
