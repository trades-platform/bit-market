import { defineStore } from "pinia"
import { nextTick, reactive, ref, watch } from "vue"
import {
  defaultIndicatorConfig,
  type ChartEngine,
  type IndicatorConfig,
} from "../components/chart/types"
import { INTERVAL_VALUES } from "../components/chart/intervals"

const STORAGE_KEY = "bit-market:chart-prefs"
// v2: rs.window changed meaning — from "trading days" to "bars of the chart's
// interval, 0 = annual-equivalent auto". A stored 260 would read as 260
// weekly/monthly bars and starve RS to all-null on those intervals.
// v3: the UI no longer offers a window input at all (a per-interval persisted
// number was a foot-gun); it always sends 0.
// v4: the benchmark checkbox list was removed — RS always runs against the
// instrument's persisted default benchmark, so a stored benchmarks list is
// dropped on load. Anything older than v4 has rs.window/benchmarks coerced.
const SCHEMA_VERSION = 4
const VALID_ENGINES: ChartEngine[] = ["echarts", "lightweight"]
const DEFAULT_INTERVALS = ["1d"]
const DEFAULT_ENGINE: ChartEngine = "lightweight"
// Batch image-wall preferences. 0 columns = responsive auto-fill.
const VALID_GRID_COLS = [0, 2, 3, 4, 6]
const DEFAULT_GRID_COLS = 0
const DEFAULT_GRID_INTERVAL = "1d"

interface StoredPrefs {
  version: number
  intervals: string[]
  config: IndicatorConfig
  engine: ChartEngine
  gridCols: number
  gridInterval: string
}

function readStorage(): unknown {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    return raw ? JSON.parse(raw) : null
  } catch {
    // Storage unavailable or corrupt JSON - treat as no saved preferences.
    return null
  }
}

function writeStorage(data: StoredPrefs): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(data))
  } catch {
    // Storage unavailable (private mode / quota) - persistence is best-effort.
  }
}

function removeStorage(): void {
  try {
    localStorage.removeItem(STORAGE_KEY)
  } catch {
    // Ignore - nothing to clear if storage is unavailable.
  }
}

// Merge a stored indicator config over the current defaults so newly added
// fields are always populated even when reading an older saved blob.
// `coerceLegacyRs` (pre-v4 blobs) resets rs.window/benchmarks: the stored
// values carry semantics the UI no longer offers (see SCHEMA_VERSION).
function mergeConfig(stored: unknown, coerceLegacyRs = false): IndicatorConfig {
  const base = defaultIndicatorConfig()
  if (!stored || typeof stored !== "object") return base
  const s = stored as Partial<IndicatorConfig>
  const obj = (v: unknown): Record<string, unknown> =>
    v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {}
  const rs = { ...base.rs, ...obj(s.rs) }
  if (coerceLegacyRs) {
    rs.window = 0
    rs.benchmarks = []
  }
  return {
    ma:
      Array.isArray(s.ma) && s.ma.length
        ? s.ma.map((m) => ({ ...base.ma[0], ...obj(m) }))
        : base.ma,
    boll: { ...base.boll, ...obj(s.boll) },
    macd: { ...base.macd, ...obj(s.macd) },
    rs,
    volume: typeof s.volume === "boolean" ? s.volume : base.volume,
  }
}

export const useChartPrefsStore = defineStore("chartPrefs", () => {
  const intervals = ref<string[]>([...DEFAULT_INTERVALS])
  const config = reactive<IndicatorConfig>(defaultIndicatorConfig())
  const engine = ref<ChartEngine>(DEFAULT_ENGINE)
  const gridCols = ref<number>(DEFAULT_GRID_COLS)
  const gridInterval = ref<string>(DEFAULT_GRID_INTERVAL)

  // Suppress the persist watchers for the duration of a reset so the cleared
  // storage is not immediately rewritten by the value changes reset triggers.
  let suppressPersist = false

  function load(): void {
    const parsed = readStorage()
    if (!parsed || typeof parsed !== "object") return
    const p = parsed as Partial<StoredPrefs>
    // Migrate older versions in place (see SCHEMA_VERSION): only rs.window /
    // rs.benchmarks handling changed, so their other prefs survive. A blob
    // from a NEWER version is discarded rather than half-understood.
    if (p.version !== SCHEMA_VERSION && (p.version ?? 0) > SCHEMA_VERSION) return

    const ivs = Array.isArray(p.intervals)
      ? p.intervals.filter((v) => INTERVAL_VALUES.includes(v))
      : []
    intervals.value = ivs.length ? ivs : [...DEFAULT_INTERVALS]

    Object.assign(config, mergeConfig(p.config, (p.version ?? 0) < 4))

    engine.value =
      typeof p.engine === "string" && VALID_ENGINES.includes(p.engine)
        ? p.engine
        : DEFAULT_ENGINE

    gridCols.value =
      typeof p.gridCols === "number" && VALID_GRID_COLS.includes(p.gridCols)
        ? p.gridCols
        : DEFAULT_GRID_COLS

    gridInterval.value =
      typeof p.gridInterval === "string" && INTERVAL_VALUES.includes(p.gridInterval)
        ? p.gridInterval
        : DEFAULT_GRID_INTERVAL
  }

  function persist(): void {
    if (suppressPersist) return
    writeStorage({
      version: SCHEMA_VERSION,
      intervals: intervals.value,
      config,
      engine: engine.value,
      gridCols: gridCols.value,
      gridInterval: gridInterval.value,
    })
  }

  function reset(): void {
    suppressPersist = true
    intervals.value = [...DEFAULT_INTERVALS]
    Object.assign(config, defaultIndicatorConfig())
    engine.value = DEFAULT_ENGINE
    gridCols.value = DEFAULT_GRID_COLS
    gridInterval.value = DEFAULT_GRID_INTERVAL
    removeStorage()
    // Re-enable persistence only after the change-driven watchers have flushed.
    nextTick(() => {
      suppressPersist = false
    })
  }

  // Seed from storage before wiring up the persist watchers so the initial
  // load does not trigger a redundant write-back.
  load()

  watch(intervals, persist, { deep: true })
  watch(config, persist, { deep: true })
  watch(engine, persist)
  watch(gridCols, persist)
  watch(gridInterval, persist)

  return { intervals, config, engine, gridCols, gridInterval, reset }
})
