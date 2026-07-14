<script setup lang="ts">
import { ref, computed, watch, onMounted } from "vue"
import { AxiosError } from "axios"
import KlineModal from "../components/chart/KlineModal.vue"
import { getOptionsChain, type OptionChain, type OptionContract } from "../api/options"

function describeError(err: unknown, fallback: string): string {
  if (err instanceof AxiosError) {
    const detail = err.response?.data?.detail
    if (typeof detail === "string") return detail
  }
  return fallback
}

// K-lines route to tdx via the umbrella cn_option domain (see design §2).
const OPTION_MARKET = "cn_option"

const chain = ref<OptionChain | null>(null)
const loading = ref(false)
const error = ref("")

const selectedUnderlying = ref("")
const selectedMonth = ref("")

// K-line modal state. klineList is a snapshot of the currently-displayed
// strike table (each row's call then put, flattened) captured when a contract
// is opened, so A/D + ←/→ can walk prev/next across the visible chain.
const showKlineModal = ref(false)
const klineList = ref<OptionContract[]>([])
const klineIndex = ref(0)

const currentContract = computed(
  () => klineList.value[klineIndex.value] ?? null,
)

async function loadChain() {
  loading.value = true
  error.value = ""
  try {
    chain.value = await getOptionsChain()
    // Pick a sensible default selection whenever the data (re)loads.
    const first = chain.value.underlyings[0]
    if (first) {
      selectedUnderlying.value = first.underlying
      selectedMonth.value = first.expiries[0]?.month ?? ""
    } else {
      selectedUnderlying.value = ""
      selectedMonth.value = ""
    }
  } catch (err) {
    error.value = describeError(err, "加载期权链失败。")
  } finally {
    loading.value = false
  }
}

const underlyings = computed(() => chain.value?.underlyings ?? [])

const currentUnderlying = computed(
  () => underlyings.value.find((u) => u.underlying === selectedUnderlying.value) ?? null,
)

const months = computed(() => currentUnderlying.value?.expiries ?? [])

const currentExpiry = computed(
  () => months.value.find((e) => e.month === selectedMonth.value) ?? null,
)

// Merge calls + puts by strike into aligned rows for a classic chain layout.
// Assumes one call and one put per (month, strike) — true for the monthly-only
// feed; weekly options (same month/strike, different week) would need the week
// folded into the key, else the duplicate-strike merge below would drop one.
const strikeRows = computed(() => {
  const exp = currentExpiry.value
  if (!exp) return []
  const byStrike = new Map<string, { call?: OptionContract; put?: OptionContract }>()
  for (const c of exp.calls) byStrike.set(c.strike, { call: c })
  for (const p of exp.puts) {
    const row = byStrike.get(p.strike) ?? {}
    row.put = p
    byStrike.set(p.strike, row)
  }
  return [...byStrike.entries()]
    .sort((a, b) => Number(a[0]) - Number(b[0]))
    .map(([strike, pair]) => ({ strike, ...pair }))
})

// When the underlying changes (via the dropdown), jump to its first expiry so
// the month selector never holds a value that no longer exists.
watch(selectedUnderlying, (u) => {
  const next = underlyings.value.find((x) => x.underlying === u)
  selectedMonth.value = next?.expiries[0]?.month ?? ""
})

function openKline(contract: OptionContract) {
  // Flatten the current expiry's strike rows in table order: at each strike the
  // call (认购) precedes the put (认沽). Snapshot at open time so the nav list
  // stays stable even if the chain reloads behind the modal.
  klineList.value = strikeRows.value.flatMap((r) => {
    const out: OptionContract[] = []
    if (r.call) out.push(r.call)
    if (r.put) out.push(r.put)
    return out
  })
  klineIndex.value = Math.max(
    0,
    klineList.value.findIndex((c) => c.code === contract.code),
  )
  showKlineModal.value = true
}

function klinePrev() {
  if (klineIndex.value > 0) klineIndex.value--
}

function klineNext() {
  if (klineIndex.value < klineList.value.length - 1) klineIndex.value++
}

// ETF-option strikes are quoted ×1000 in the symbol (e.g. "3900" == ¥3.900);
// show the actual price. Index/CF-option strikes are points, left as-is. The
// contract name is the only place the instrument class is visible.
function fmtStrike(strike: string, name: string): string {
  if (!name.includes("ETF")) return strike
  const price = Number(strike) / 1000
  return Number.isFinite(price) ? String(price) : strike
}

onMounted(loadChain)
</script>

<template>
  <div>
    <!-- Toolbar: underlying + expiry + refresh -->
    <div class="flex flex-wrap items-center gap-2">
      <select
        v-model="selectedUnderlying"
        class="rounded-md border border-gray-300 px-2.5 py-1.5 text-sm font-medium text-gray-700 focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
      >
        <option v-for="u in underlyings" :key="u.underlying" :value="u.underlying">
          {{ u.underlying }}
        </option>
      </select>
      <select
        v-if="months.length > 0"
        v-model="selectedMonth"
        class="rounded-md border border-gray-300 px-2.5 py-1.5 text-sm font-medium text-gray-700 focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
      >
        <option v-for="e in months" :key="e.month" :value="e.month">{{ e.month }}月</option>
      </select>
      <button
        type="button"
        :disabled="loading"
        title="刷新期权链"
        class="inline-flex shrink-0 items-center gap-1.5 rounded-md border border-gray-300 bg-white px-2.5 py-1.5 text-sm font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
        @click="loadChain"
      >
        <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
          <path
            stroke-linecap="round"
            stroke-linejoin="round"
            d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"
          />
        </svg>
        {{ loading ? "刷新中…" : "刷新" }}
      </button>
      <span v-if="currentExpiry" class="text-sm text-gray-500">
        {{ strikeRows.length }} 个行权价 · {{ currentExpiry.calls.length }} 认购 / {{ currentExpiry.puts.length }} 认沽
      </span>
    </div>

    <p v-if="error" class="mt-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>

    <!-- Chain: Call | Strike | Put -->
    <div class="mt-4 overflow-hidden rounded-xl border border-gray-200 bg-white shadow-sm">
      <table v-if="currentExpiry && strikeRows.length" class="w-full text-left text-sm">
        <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase tracking-wide text-gray-500">
          <tr>
            <th class="px-4 py-2 text-right font-medium">认购</th>
            <th class="px-4 py-2 text-center font-medium">行权价</th>
            <th class="px-4 py-2 text-left font-medium">认沽</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-gray-100">
          <tr v-for="row in strikeRows" :key="row.strike" class="hover:bg-gray-50">
            <td class="px-4 py-1.5 text-right">
              <button
                v-if="row.call"
                type="button"
                class="text-blue-600 hover:text-blue-800 hover:underline"
                :title="row.call.code"
                @click="openKline(row.call)"
              >
                {{ row.call.name }}
              </button>
            </td>
            <td class="px-4 py-1.5 text-center font-mono text-gray-900">
              {{ fmtStrike(row.strike, row.call?.name ?? row.put?.name ?? "") }}
            </td>
            <td class="px-4 py-1.5 text-left">
              <button
                v-if="row.put"
                type="button"
                class="text-blue-600 hover:text-blue-800 hover:underline"
                :title="row.put.code"
                @click="openKline(row.put)"
              >
                {{ row.put.name }}
              </button>
            </td>
          </tr>
        </tbody>
      </table>
      <!-- Empty / loading state -->
      <p v-else class="px-4 py-10 text-center text-sm text-gray-500">
        {{
          loading
            ? "加载中…"
            : underlyings.length
              ? "该到期月暂无合约。"
              : "暂无期权数据。请先在「系统管理 → 标的管理 → 期权」中同步 ETF 期权合约。"
        }}
      </p>
    </div>

    <KlineModal
      v-if="showKlineModal && currentContract"
      :key="currentContract.code"
      :symbol="currentContract.code"
      :name="currentContract.name"
      :market="OPTION_MARKET"
      :has-prev="klineIndex > 0"
      :has-next="klineIndex < klineList.length - 1"
      :position="klineList.length > 1 ? `${klineIndex + 1} / ${klineList.length}` : ''"
      @close="showKlineModal = false"
      @prev="klinePrev"
      @next="klineNext"
    />
  </div>
</template>
