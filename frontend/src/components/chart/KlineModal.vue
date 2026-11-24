<script setup lang="ts">
import { ref, watch, nextTick, computed, onMounted, onBeforeUnmount } from "vue"
import { storeToRefs } from "pinia"
import KLineChart from "./KLineChart.vue"
import IndicatorControls from "./IndicatorControls.vue"
import { getKlinePayload } from "../../api/kline"
import { type ChartPayload } from "./types"
import { ALL_INTERVALS, type IntervalDef } from "./intervals"
import { useChartPrefsStore } from "../../stores/chartPrefs"
import { useViewportTier } from "../../composables/useViewportTier"
import { futuresVarietyFamily } from "../../utils/futures"
import GroupAssignMenu from "./GroupAssignMenu.vue"
import { type InstrumentType } from "../../api/instruments"
import {
  getRsMapping,
  listRsBenchmarks,
  setDefaultBenchmark,
  type RsBenchmarkItem,
} from "../../api/relativeStrength"
const props = defineProps<{
  symbol: string
  name?: string
  market?: string
  // Instrument type of the charted symbol. Enables the in-chart 加入分组 control
  // for groupable types; omit (or pass a non-groupable type like "sector") to
  // hide it.
  type?: InstrumentType
  hasPrev?: boolean
  hasNext?: boolean
  position?: string
  showConstituents?: boolean
  // A higher overlay (the constituents browser opened via the 成分股 button) is
  // currently on top and handles its own keys. Suppress our key handling so a
  // single Escape peels off only that overlay and returns here, instead of both
  // layers closing at once.
  overlayOpen?: boolean
}>()

const emit = defineEmits<{ close: []; prev: []; next: []; constituents: [] }>()

// Types that support user groups (sector boards are excluded — they have no
// group backing). The 加入分组 control only renders for these.
const GROUPABLE_TYPES = new Set<InstrumentType>([
  "etf",
  "cn_stock",
  "hk_stock",
  "us_stock",
  "futures",
])
const canAssignGroup = computed(
  () => props.type != null && GROUPABLE_TYPES.has(props.type),
)
// Whether the group-assign popover is open, so Escape / navigation keys treat
// it as a nested layer (see onKeydown).
const groupMenuOpen = ref(false)

// Form inputs that don't take text and don't use the arrow keys — navigation
// stays active while they're focused (e.g. the MA enable checkbox or color
// swatch in 指标设置). Text/number/search inputs, textarea, select and
// contenteditable capture the keys, so navigation is suppressed for those.
const NON_TEXT_INPUTS = new Set([
  "button",
  "submit",
  "reset",
  "image",
  "checkbox",
  "radio",
  "color",
  "file",
])

function onKeydown(e: KeyboardEvent) {
  if (props.overlayOpen) return
  // Ignore OS key-repeat: holding a key steps once, not ~30×/s.
  if (e.repeat) return
  if (e.key === "Escape") {
    // Our own group popover is a nested layer: one Escape closes it and returns
    // here, rather than dismissing the whole chart in a single press.
    // preventDefault marks the key consumed, so a dialog underneath (e.g. the strategy detail)
    // never acts on it, whatever the order of the window listeners.
    e.preventDefault()
    if (groupMenuOpen.value) {
      groupMenuOpen.value = false
      return
    }
    emit("close")
    return
  }
  // While the group popover is open, swallow navigation keys so A/D/arrows
  // don't switch symbols out from under it.
  if (groupMenuOpen.value) return
  // Skip while a text-entry field has focus (e.g. an MA-period input) so the
  // key reaches the input, not the chart.
  const el = e.target as HTMLElement | null
  if (
    el &&
    (el.tagName === "TEXTAREA" ||
      el.tagName === "SELECT" ||
      el.isContentEditable ||
      (el.tagName === "INPUT" && !NON_TEXT_INPUTS.has((el as HTMLInputElement).type)))
  )
    return
  // ←/→ (and A/D) step through the batch. e.code = physical key, so it's
  // case- and CapsLock-independent and matches the WASD convention.
  const prev = e.code === "ArrowLeft" || e.code === "KeyA"
  const next = e.code === "ArrowRight" || e.code === "KeyD"
  if (prev && props.hasPrev) emit("prev")
  else if (next && props.hasNext) emit("next")
}
onMounted(() => {
  window.addEventListener("keydown", onKeydown)
})
onBeforeUnmount(() => window.removeEventListener("keydown", onKeydown))

// Persisted view preferences (intervals, indicator config) are the single
// source of truth. The store is seeded from localStorage on first use, so
// binding to it both restores prior settings and writes changes back.
const prefs = useChartPrefsStore()
const { intervals: selected, config } = storeToRefs(prefs)

// RS selector context: the benchmark catalogue plus this symbol's persisted
// default benchmark, so the settings panel can show/change what the RS pane
// runs against (requests otherwise silently reuse whatever benchmark list the
// shared prefs last stored).
const rsBenchmarks = ref<RsBenchmarkItem[]>([])
const rsDefault = ref<string | null>(null)
// The persisted default's display name, for the cross-family append below.
const rsDefaultName = ref<string | null>(null)
// View-scoped temporary benchmark switch (pane picker): merged into every
// interval's request as an explicit benchmark list; resets on symbol change.
const rsOverride = ref<string | null>(null)
const rsCatalogue = computed(() => {
  // Family-scoped picker: the chart's own benchmark family only — 南华 for
  // commodity varieties, the equity family for stock-index futures (their
  // default is the parent index), the HK/US families for their markets'
  // charts, and the equity family for every other chart. Picker scope, not
  // access control: the catalogue API stays unscoped and explicit requests
  // are served as given.
  const market = props.market || null
  let family = "cn_index"
  if (market?.startsWith("cn_future")) {
    family =
      futuresVarietyFamily(props.symbol) === "other" ? "cn_future_index" : "cn_index"
  } else if (market === "hk_stock" || market === "us_stock") {
    family = market
  }
  const options = rsBenchmarks.value
    .filter((b) => b.market === family)
    .map((b) => ({ code: b.code, name: b.name }))
  // A cross-family default saved before scoping stays listed — visible and
  // changeable, never silently hidden.
  if (rsDefault.value && !options.some((o) => o.code === rsDefault.value)) {
    options.push({
      code: rsDefault.value,
      name: rsDefaultName.value ?? rsDefault.value,
    })
  }
  return { options, persistedDefault: rsDefault.value }
})

function rsType(): InstrumentType | null {
  // Derive the mapping type from the REQUEST's market, exactly as the
  // backend does (market "cn_etf" → etf rows; a 板块 domain → sector rows;
  // a cn_future* domain → futures rows; anything else CN → cn_stock rows).
  // props.type disagrees with that for ETFs (callers pass market="" for
  // non-futures, which the request layer drops → cn_stock rows), and a
  // default saved under a different row type than the one the chart
  // resolves never takes effect.
  const SECTOR_DOMAINS = [
    "cn_industry",
    "cn_concept",
    "cn_strategy",
    "cn_sw_l1",
    "cn_sw_l2",
    "cn_sw_l3",
  ] // mirrors app/core/markets.py SECTOR_DOMAINS
  const market = props.market || null
  if (SECTOR_DOMAINS.includes(market ?? "")) return "sector"
  if (market === "cn_etf") return "etf"
  if (market == null || market === "cn_stock") return "cn_stock"
  if (market.startsWith("cn_future")) return "futures"
  if (market === "hk_stock") return "hk_stock"
  if (market === "us_stock") return "us_stock"
  return null
}

async function loadRsContext(): Promise<void> {
  try {
    if (!rsBenchmarks.value.length) rsBenchmarks.value = await listRsBenchmarks()
  } catch {
    // Selector metadata only; the pane falls back to server defaults.
  }
  const t = rsType()
  if (!t) return
  try {
    const mapping = await getRsMapping(t, props.symbol)
    const def = mapping.find((m) => m.is_default)
    rsDefault.value = def?.code ?? null
    rsDefaultName.value = def?.name ?? null
  } catch {
    rsDefault.value = null
    rsDefaultName.value = null
  }
}

async function onSetDefault(code: string): Promise<void> {
  const t = rsType()
  if (!t) return
  try {
    await setDefaultBenchmark(t, props.symbol, code)
    rsDefault.value = code
    rsDefaultName.value =
      rsBenchmarks.value.find((b) => b.code === code)?.name ?? code
  } catch {
    // A non-persistent default degrades the affordance, not the chart.
  }
}

function onRsBenchmarkChange(code: string): void {
  rsOverride.value = code
  // Every interval re-requests so all RS panes re-render against the pick.
  loadAll()
}
const showSettings = ref(false)
// On phones the interval / settings controls collapse into a second toolbar
// row toggled by a single button, instead of wrapping all nine interval chips
// onto the header and eating half the viewport.
const toolbarOpen = ref(false)
const tier = useViewportTier()
const isPhone = computed(() => tier.value === "phone")

// Per-interval data
const payloads = ref<Record<string, ChartPayload | null>>({})
const loadingKeys = ref<string[]>([])
const errors = ref<Record<string, string>>({})

const selectedIntervals = computed(() =>
  ALL_INTERVALS.filter((iv) => selected.value.includes(iv.value))
)

// Phones stack every interval in a single column (a 2-up interactive chart is
// ~175px wide — crosshair/axis become unusable), so each chart gets a fixed,
// readable height and the body scrolls. Tablet/desktop keep the 2-column grid.
const gridCols = computed(() =>
  isPhone.value ? 1 : Math.min(selectedIntervals.value.length, 2)
)

// The body is a 2-column grid: 1-2 intervals fit one row at full height; 3-4
// span two rows, so halving the height keeps both rows in the viewport; 5+
// add a third row that overflows into the scrollable body. dvh tracks the
// mobile browser's dynamic viewport so the address bar doesn't clip charts.
const chartHeight = computed(() => {
  if (isPhone.value) return "60dvh"
  return selectedIntervals.value.length <= 2
    ? "calc(100dvh - 160px)"
    : "calc((100dvh - 180px) / 2)"
})

function toggleInterval(iv: IntervalDef) {
  const idx = selected.value.indexOf(iv.value)
  if (idx >= 0) {
    if (selected.value.length > 1) selected.value.splice(idx, 1)
  } else {
    selected.value.push(iv.value)
  }
}

// Request epoch: rapid benchmark/symbol switches fire overlapping loadAll()s;
// only responses from the newest batch may write their payload (a slow earlier
// response would otherwise overwrite the chart with a stale benchmark). The
// epoch is bumped once per batch in loadAll and only read here — a
// per-interval increment makes sibling requests in the same batch drop each
// other's responses, blanking every chart but the last selected interval.
let requestEpoch = 0

async function loadInterval(iv: IntervalDef) {
  const seq = requestEpoch
  loadingKeys.value.push(iv.value)
  delete errors.value[iv.value]
  try {
    const requestConfig = rsOverride.value
      ? { ...config.value, rs: { ...config.value.rs, benchmarks: [rsOverride.value] } }
      : config.value
    const payload = await getKlinePayload(props.symbol, requestConfig, iv.value, iv.start, props.market)
    if (seq !== requestEpoch) return
    payloads.value[iv.value] = payload
  } catch {
    errors.value[iv.value] = "加载失败"
  } finally {
    loadingKeys.value = loadingKeys.value.filter((k) => k !== iv.value)
  }
}

async function loadAll() {
  // New batch → new epoch: in-flight responses from the previous batch are
  // dropped when they land (see requestEpoch above).
  requestEpoch++
  await Promise.all(selectedIntervals.value.map(loadInterval))
}

// `config`/`selected` come from the shared chartPrefs store, so an edit made in
// ANOTHER mounted KlineModal (e.g. a constituent's child chart opened on top of
// us via the 成分股 button) mutates the same objects these watchers observe.
// While such an overlay is open we're hidden, so defer the (network) reload:
// just mark ourselves stale and catch up once, when the overlay closes.
const staleWhileHidden = ref(false)

// Watch selected changes → load any interval that has no payload yet.
// Note: `selected` is mutated in place (push/splice), so a deep watcher gives
// the same reference for cur/prev. Diff against loaded payloads instead.
watch(selected, () => {
  if (props.overlayOpen) {
    staleWhileHidden.value = true
    return
  }
  selectedIntervals.value.forEach((iv) => {
    if (payloads.value[iv.value] == null && !loadingKeys.value.includes(iv.value)) {
      loadInterval(iv)
    }
  })
}, { deep: true })

// Watch config changes → reload all
watch(config, () => {
  if (props.overlayOpen) {
    staleWhileHidden.value = true
    return
  }
  loadAll()
}, { deep: true })

// Overlay closed → if the shared store changed while we were hidden, refresh now
// so the chart reflects the current config/interval set on return.
watch(() => props.overlayOpen, (overlay) => {
  if (!overlay && staleWhileHidden.value) {
    staleWhileHidden.value = false
    loadAll()
  }
})

// Initial load
watch(() => props.symbol, (_next, _prev) => {
  payloads.value = {}
  rsOverride.value = null
  loadRsContext()
  // Safety: never let the group popover carry over to a new symbol. If it were
  // left open (e.g. the host reuses this instance without a :key remount), its
  // `groupMenuOpen` guard would keep swallowing the A/D navigation keys.
  groupMenuOpen.value = false
  nextTick(() => loadAll())
}, { immediate: true })
</script>

<template>
  <div class="fixed inset-0 z-50 flex flex-col bg-white">
    <!-- Header -->
    <header class="relative z-30 border-b border-gray-200 px-3 py-2 md:flex md:items-center md:gap-4 md:px-5 md:py-3">
      <h2 class="min-w-0 truncate text-base font-semibold text-gray-800 md:text-lg">
        {{ name || symbol }}
        <span v-if="name" class="ml-1.5 text-sm font-normal text-gray-400 md:ml-2">{{ symbol }}</span>
      </h2>

      <!-- Controls: mobile's own row under the title (nav left, actions
           right) so the title keeps the full first row; desktop collapses
           back into the header's single row. -->
      <div class="mt-1.5 flex items-center gap-2 md:mt-0 md:min-w-0 md:flex-1 md:gap-4">
        <!-- Batch navigation (prev / position / next) -->
        <div v-if="position" class="flex shrink-0 items-center gap-1">
          <button
            type="button"
            class="flex h-8 w-8 items-center justify-center rounded text-gray-500 enabled:hover:bg-gray-100 disabled:opacity-30"
            title="上一个 (← / A)"
            :disabled="!hasPrev"
            @click="emit('prev')"
          >‹</button>
          <span class="min-w-12 text-center text-xs tabular-nums text-gray-400">{{ position }}</span>
          <button
            type="button"
            class="flex h-8 w-8 items-center justify-center rounded text-gray-500 enabled:hover:bg-gray-100 disabled:opacity-30"
            title="下一个 (→ / D)"
            :disabled="!hasNext"
            @click="emit('next')"
          >›</button>
        </div>

        <!-- Interval toggles (desktop inline) -->
        <div class="hidden flex-wrap gap-1 md:flex">
          <button
            v-for="iv in ALL_INTERVALS"
            :key="iv.value"
            type="button"
            class="rounded px-2.5 py-1 text-xs font-medium transition"
            :class="selected.includes(iv.value)
              ? 'bg-blue-600 text-white'
              : 'bg-gray-100 text-gray-600 hover:bg-gray-200'"
            @click="toggleInterval(iv)"
          >{{ iv.label }}</button>
        </div>

        <div class="ml-auto flex items-center gap-1.5 md:gap-2">
          <!-- 加入分组 (only for groupable instrument types) -->
          <GroupAssignMenu
            v-if="canAssignGroup && props.type"
            v-model:open="groupMenuOpen"
            :type="props.type"
            :code="symbol"
            :name="name"
          />

          <!-- 成分股 (opt-in; parent opens the constituent browser) -->
          <button
            v-if="showConstituents"
            type="button"
            class="flex h-9 items-center gap-1.5 rounded border border-gray-200 px-3 text-sm font-medium text-gray-600 hover:bg-gray-50"
            title="查看成分股"
            aria-label="查看成分股"
            @click="emit('constituents')"
          >
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="h-4 w-4">
              <path stroke-linecap="round" stroke-linejoin="round" d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01" />
            </svg>
            <span class="hidden md:inline">成分股</span>
          </button>

          <!-- Settings toggle (desktop; mobile opens it from the toolbar row) -->
          <button
            type="button"
            class="hidden h-9 w-9 items-center justify-center rounded border border-gray-200 text-gray-600 hover:bg-gray-50 md:flex"
            title="指标设置"
            @click="showSettings = !showSettings"
          >
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="h-4 w-4">
              <circle cx="12" cy="12" r="3" />
              <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
            </svg>
          </button>

          <!-- Mobile toolbar toggle (intervals + settings). -->
          <button
            type="button"
            class="flex h-9 items-center gap-1.5 rounded border border-gray-200 px-3 text-sm text-gray-600 hover:bg-gray-50 md:hidden"
            :class="toolbarOpen ? 'bg-gray-100' : ''"
            @click="toolbarOpen = !toolbarOpen"
          >
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="h-4 w-4">
              <path d="M4 6h16M4 12h16M4 18h16" />
            </svg>
            <span>{{ selected.length }} 周期</span>
          </button>

          <!-- Close -->
          <button
            type="button"
            class="flex h-9 w-9 items-center justify-center rounded text-gray-400 hover:bg-gray-100 hover:text-gray-600"
            @click="emit('close')"
          >✕</button>
        </div>
      </div>
    </header>

    <!-- Mobile toolbar row: horizontally scrollable interval chips, no wrap. -->
    <div
      v-if="toolbarOpen"
      class="z-20 flex items-center gap-2 overflow-x-auto border-b border-gray-200 bg-gray-50 px-3 py-2 md:hidden"
      style="-webkit-overflow-scrolling: touch"
    >
      <div class="flex shrink-0 items-center gap-1">
        <button
          v-for="iv in ALL_INTERVALS"
          :key="iv.value"
          type="button"
          class="shrink-0 rounded-full px-3 py-1.5 text-xs font-medium transition"
          :class="selected.includes(iv.value)
            ? 'bg-blue-600 text-white'
            : 'bg-white text-gray-600 ring-1 ring-gray-200'"
          @click="toggleInterval(iv)"
        >{{ iv.label }}</button>
      </div>
      <span class="h-5 w-px shrink-0 bg-gray-300" />
      <button
        type="button"
        class="flex shrink-0 items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-medium text-gray-600 ring-1 ring-gray-200"
        @click="showSettings = true; toolbarOpen = false"
      >
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="h-3.5 w-3.5">
          <circle cx="12" cy="12" r="3" />
          <path d="M19.4 12.9a7.6 7.6 0 0 0 0-1.8l1.9-1.5-1.9-3.2-2.3.9a7.6 7.6 0 0 0-1.5-.9l-.4-2.4h-3.6l-.4 2.4a7.6 7.6 0 0 0-1.5.9l-2.3-.9-1.9 3.2 1.9 1.5a7.6 7.6 0 0 0 0 1.8l-1.9 1.5 1.9 3.2 2.3-.9a7.6 7.6 0 0 0 1.5.9l.4 2.4h3.6l.4-2.4a7.6 7.6 0 0 0 1.5-.9l2.3.9 1.9-3.2z" />
        </svg>
        指标
      </button>
    </div>

    <!-- Body -->
    <div class="min-h-0 flex-1 overflow-y-auto p-3 md:p-4">
      <div
        :class="gridCols > 1 ? 'grid gap-4' : 'flex flex-col gap-3'"
        :style="gridCols > 1 ? `grid-template-columns: repeat(${gridCols}, 1fr)` : ''"
      >
        <div
          v-for="iv in selectedIntervals"
          :key="iv.value"
          class="overflow-hidden rounded-lg border border-gray-200"
          style="isolation: isolate; transform: translateZ(0)"
        >
          <div class="border-b border-gray-100 px-3 py-1.5 text-xs font-medium text-gray-500">
            {{ iv.label }}
          </div>
          <div v-if="loadingKeys.includes(iv.value)" class="flex items-center justify-center text-gray-400" :style="{ height: chartHeight }">加载中…</div>
          <div v-else-if="errors[iv.value]" class="flex items-center justify-center text-red-500" :style="{ height: chartHeight }">{{ errors[iv.value] }}</div>
          <KLineChart
            v-else
            :payload="payloads[iv.value] ?? null"
            :height="chartHeight"
            :rs-catalogue="rsCatalogue"
            @rs-benchmark-change="onRsBenchmarkChange"
            @rs-default-set="onSetDefault"
          />
        </div>
      </div>
    </div>

    <!-- Settings: right rail on desktop, bottom sheet on mobile. -->
    <div v-if="showSettings" class="fixed inset-0 z-40 md:inset-auto md:bottom-0 md:right-0 md:top-[57px]">
      <!-- Mobile backdrop closes the sheet on tap. -->
      <div class="absolute inset-0 bg-black/30 md:hidden" @click="showSettings = false" />

      <div
        class="absolute bottom-0 left-0 right-0 max-h-[75vh] overflow-y-auto rounded-t-xl border-t border-gray-200 bg-white p-4 shadow-lg md:static md:h-full md:max-h-none md:w-64 md:rounded-none md:border-l md:border-t-0 md:shadow-lg"
      >
        <div class="mb-3 flex items-center justify-between">
          <p class="text-sm font-semibold text-gray-700">指标设置</p>
          <button type="button" class="text-gray-400 hover:text-gray-600" @click="showSettings = false">✕</button>
        </div>

        <IndicatorControls :config="config" />

        <!-- Reset preferences -->
        <button
          type="button"
          class="mt-4 w-full rounded border border-gray-200 px-3 py-1.5 text-xs font-medium text-gray-600 hover:bg-gray-50"
          @click="prefs.reset()"
        >恢复默认设置</button>
      </div>
    </div>
  </div>
</template>
