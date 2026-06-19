<script setup lang="ts">
// 板块 (sector) view.
//
// Lists A-share 板块 by category (行业 / 概念 / 申万…) and drills into a board's
// 成分股. Data comes entirely through ``core_data.get_members`` — surfaced as
// ``GET /market/members/{code}`` (see ``api/members.ts``) — the same path the
// index/ETF constituent dialog uses:
//   * board list   -> getMembers(category, category)   (code == domain)
//   * constituents -> getMembers(boardName, category)  (board name resolves
//                                                       inside TDX's cache)
// The main page mirrors the 股票 page layout: a category selector + a single
// board table. Clicking a board opens a full-screen 成分股 overlay (matching the
// ETF constituent dialog); from there the board's own K-line (addressed by name,
// routed to tdx via the sector domain) and each constituent's K-line are reachable.
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue"
import { getMembers, type MemberItem } from "../api/members"
import KlineModal from "../components/chart/KlineModal.vue"

// Category options mirror TDX's board types (core_data ``_BOARD_TYPE_MAP``).
const CATEGORIES = [
  { value: "cn_industry", label: "行业" },
  { value: "cn_concept", label: "概念" },
  { value: "cn_strategy", label: "策略" },
  { value: "cn_sw_l1", label: "申万一级" },
  { value: "cn_sw_l2", label: "申万二级" },
  { value: "cn_sw_l3", label: "申万三级" },
] as const
type Category = (typeof CATEGORIES)[number]["value"]
const category = ref<Category>("cn_industry")
const categoryLabel = computed(
  () => CATEGORIES.find((c) => c.value === category.value)!.label,
)

// Board list for the active category (main page).
const boards = ref<MemberItem[]>([])
const loadingBoards = ref(false)
const boardsError = ref("")
const filter = ref("")
const filteredBoards = computed(() => {
  const q = filter.value.trim()
  if (!q) return boards.value
  return boards.value.filter((b) => b.name.includes(q) || b.code.includes(q))
})

// Drill-down overlay: the selected board's 成分股.
const selectedBoard = ref<string | null>(null)
const members = ref<MemberItem[]>([])
const loadingMembers = ref(false)
const membersError = ref("")

// Constituent-stock chart.
const kline = ref<{ code: string; name: string } | null>(null)
function openKline(code: string, name: string) {
  kline.value = { code, name }
}

// The board's own K-line. Boards are addressed by name and routed to tdx via
// market=<sector domain> (the resolver only maps a board name correctly when
// ``market`` is the sector domain). See app/api/market.py ``_load_ohlc``.
const boardKline = ref<string | null>(null)
function openBoardKline(name: string) {
  boardKline.value = name
}

// Monotonic request ids guard against stale responses when the category or
// board changes mid-fetch (each category's first load is ~1.5s; a fast switch
// could otherwise let an older response overwrite the current view).
let boardReqId = 0
let membersReqId = 0

async function loadBoards(cat: Category) {
  const reqId = ++boardReqId
  loadingBoards.value = true
  boardsError.value = ""
  boards.value = []
  selectedBoard.value = null
  members.value = []
  filter.value = ""
  try {
    const res = await getMembers(cat, cat)
    if (reqId !== boardReqId) return // a newer request superseded this one
    boards.value = res.members
  } catch {
    if (reqId !== boardReqId) return
    boardsError.value = "加载板块列表失败"
  } finally {
    if (reqId === boardReqId) loadingBoards.value = false
  }
}

async function openBoard(name: string) {
  const reqId = ++membersReqId
  selectedBoard.value = name
  loadingMembers.value = true
  membersError.value = ""
  members.value = []
  try {
    const res = await getMembers(name, category.value)
    if (reqId !== membersReqId) return
    members.value = res.members
  } catch {
    if (reqId !== membersReqId) return
    membersError.value = "加载成分股失败"
  } finally {
    if (reqId === membersReqId) loadingMembers.value = false
  }
}

function closeBoard() {
  selectedBoard.value = null
  members.value = []
}

// ESC closes the overlay (unless a child chart is open — it handles its own ESC).
function onEsc(e: KeyboardEvent) {
  if (e.key !== "Escape") return
  if (kline.value || boardKline.value) return
  if (selectedBoard.value) closeBoard()
}

onMounted(() => {
  window.addEventListener("keydown", onEsc)
  loadBoards(category.value)
})
onBeforeUnmount(() => window.removeEventListener("keydown", onEsc))
watch(category, (cat) => loadBoards(cat))
</script>

<template>
  <div>
    <!-- Toolbar: category selector + name filter (mirrors the 股票 page) -->
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-wrap items-center gap-2">
        <select
          v-model="category"
          class="rounded-md border border-gray-300 px-2.5 py-1.5 text-sm font-medium text-gray-700 focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
        >
          <option v-for="cat in CATEGORIES" :key="cat.value" :value="cat.value">
            {{ cat.label }}
          </option>
        </select>
        <input
          v-model="filter"
          type="search"
          placeholder="筛选板块…"
          class="w-40 rounded-md border border-gray-300 px-2.5 py-1.5 text-sm focus:border-blue-500 focus:ring-1 focus:ring-blue-500"
        />
      </div>
      <span v-if="boards.length" class="text-sm text-gray-500">
        共 <strong class="text-gray-900">{{ boards.length }}</strong> 个板块
      </span>
    </div>

    <p v-if="boardsError" class="mt-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ boardsError }}
    </p>

    <!-- Board list -->
    <section
      class="mt-4 rounded-xl border border-gray-200 bg-white shadow-sm"
    >
      <table v-if="filteredBoards.length" class="w-full text-left text-sm">
        <thead
          class="sticky top-0 border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500"
        >
          <tr>
            <th class="px-4 py-3 font-medium">板块名称</th>
            <th class="px-4 py-3 text-right font-medium">成分股</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="b in filteredBoards"
            :key="b.code"
            class="border-b border-gray-100 hover:bg-gray-50"
          >
            <td class="px-4 py-2.5">
              <button
                type="button"
                class="text-blue-600 hover:text-blue-800 hover:underline"
                :title="`查看 ${b.name} K线`"
                @click="openBoardKline(b.name)"
              >
                {{ b.name }}
              </button>
            </td>
            <td class="px-4 py-2.5 text-right">
              <button
                type="button"
                class="rounded-md border border-gray-300 bg-white px-2.5 py-1 text-xs font-medium text-gray-700 transition hover:bg-gray-50"
                :title="`查看 ${b.name} 成分股`"
                @click="openBoard(b.name)"
              >
                成分股
              </button>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else class="px-4 py-10 text-center text-sm text-gray-400">
        {{ loadingBoards ? "加载中…" : boards.length ? "没有匹配的板块。" : "暂无板块数据。" }}
      </p>
    </section>

    <!-- 成分股 overlay (full-screen, like the ETF constituent dialog) -->
    <div
      v-if="selectedBoard"
      class="fixed inset-0 z-40 flex flex-col bg-white"
    >
      <header
        class="flex items-center gap-2 border-b border-gray-200 px-3 py-2 md:gap-4 md:px-5 md:py-3"
      >
        <button
          type="button"
          class="flex h-9 w-9 items-center justify-center rounded text-gray-400 hover:bg-gray-100 hover:text-gray-600"
          title="返回"
          @click="closeBoard"
        >
          <svg class="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M15 19l-7-7 7-7" />
          </svg>
        </button>
        <h2 class="min-w-0 truncate text-base font-semibold text-gray-800 md:text-lg">
          <button
            type="button"
            class="text-blue-600 hover:text-blue-800 hover:underline"
            :title="`查看 ${selectedBoard} 板块K线`"
            @click="openBoardKline(selectedBoard)"
          >
            {{ selectedBoard }}
          </button>
          <span class="ml-1.5 text-sm font-normal text-gray-400 md:ml-2">{{ categoryLabel }}板块</span>
        </h2>
        <div class="ml-auto flex items-center gap-1.5 md:gap-2">
          <span v-if="members.length" class="text-sm text-gray-500">
            成分 <strong class="text-gray-900">{{ members.length }}</strong> 只
          </span>
          <button
            type="button"
            class="flex h-9 w-9 items-center justify-center rounded text-gray-400 hover:bg-gray-100 hover:text-gray-600"
            @click="closeBoard"
          >
            ✕
          </button>
        </div>
      </header>

      <div class="min-h-0 flex-1 overflow-auto">
        <p v-if="loadingMembers" class="py-20 text-center text-sm text-gray-400">加载中…</p>
        <p v-else-if="membersError" class="py-20 text-center text-sm text-red-600">{{ membersError }}</p>
        <p v-else-if="!members.length" class="py-20 text-center text-sm text-gray-400">暂无成分股数据。</p>
        <table v-else class="w-full text-left text-sm">
          <thead
            class="sticky top-0 border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500"
          >
            <tr>
              <th class="px-4 py-2.5 font-medium">代码</th>
              <th class="px-4 py-2.5 font-medium">名称</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="m in members"
              :key="m.code"
              class="border-b border-gray-100 hover:bg-gray-50"
            >
              <td class="px-4 py-2 font-mono text-gray-700">{{ m.code }}</td>
              <td class="px-4 py-2">
                <button
                  type="button"
                  class="text-blue-600 hover:text-blue-800 hover:underline"
                  :title="`查看 ${m.name} K线`"
                  @click="openKline(m.code, m.name)"
                >
                  {{ m.name }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Constituent-stock chart (cover-return) -->
    <KlineModal
      v-if="kline"
      :symbol="kline.code"
      :name="kline.name"
      market="cn_stock"
      @close="kline = null"
    />

    <!-- Board chart: address by name, route to tdx via the sector domain -->
    <KlineModal
      v-if="boardKline"
      :symbol="boardKline"
      :name="`${boardKline}（${categoryLabel}板块）`"
      :market="category"
      @close="boardKline = null"
    />
  </div>
</template>
