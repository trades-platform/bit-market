import { defineStore } from "pinia"
import { nextTick, reactive, ref, watch } from "vue"
import {
  defaultIndicatorConfig,
  type IndicatorConfig,
} from "../components/chart/types"
import { INTERVAL_VALUES } from "../components/chart/intervals"
import { getChartPreferences, putChartPreferences } from "../api/preferences"
import { useAuthStore } from "./auth"

const STORAGE_KEY = "bit-market:chart-prefs"
// v5 is the first server-synced generation: the server document is the
// source of truth and localStorage is only a first-paint cache, so the
// client no longer carries migration knowledge — a cache whose version is
// not current is ignored for rendering (the server document corrects it
// within moments) and, if it predates the sync, adopted once by pushing it
// to the server (server-side migration).
const SCHEMA_VERSION = 5
const DEFAULT_INTERVALS = ["1d"]
// Batch image-wall preferences. 0 columns = responsive auto-fill.
const VALID_GRID_COLS = [0, 2, 3, 4, 6]
const DEFAULT_GRID_COLS = 0
const DEFAULT_GRID_INTERVAL = "1d"

interface StoredPrefs {
  version: number
  intervals: string[]
  config: IndicatorConfig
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

// Merge a stored indicator config over the current defaults so missing
// fields are always populated. The document is already at the current
// schema generation by the time it reaches here (older generations are
// migrated server-side), so no legacy coercion remains client-side.
function mergeConfig(stored: unknown): IndicatorConfig {
  const base = defaultIndicatorConfig()
  if (!stored || typeof stored !== "object") return base
  const s = stored as Partial<IndicatorConfig>
  const obj = (v: unknown): Record<string, unknown> =>
    v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {}
  const trend = obj(s.trend)
  return {
    ma:
      Array.isArray(s.ma) && s.ma.length
        ? s.ma.map((m) => ({ ...base.ma[0], ...obj(m) }))
        : base.ma,
    boll: { ...base.boll, ...obj(s.boll) },
    macd: { ...base.macd, ...obj(s.macd) },
    rs: { ...base.rs, ...obj(s.rs) },
    trend: {
      enabled: typeof trend.enabled === "boolean" ? trend.enabled : base.trend.enabled,
    },
    volume: typeof s.volume === "boolean" ? s.volume : base.volume,
  }
}

export const useChartPrefsStore = defineStore("chartPrefs", () => {
  const intervals = ref<string[]>([...DEFAULT_INTERVALS])
  const config = reactive<IndicatorConfig>(defaultIndicatorConfig())
  const gridCols = ref<number>(DEFAULT_GRID_COLS)
  const gridInterval = ref<string>(DEFAULT_GRID_INTERVAL)

  // Suppress the persist watchers for the duration of a reset or a server
  // apply so neither the cleared storage nor the just-fetched document is
  // immediately rewritten/pushed by the change-driven watchers.
  let suppressPersist = false
  // Server push only starts after the first successful sync — before that,
  // local edits stay local so they cannot create a server document ahead
  // of the one-time adoption decision.
  let serverSynced = false
  // A pre-sync local cache awaiting the adoption decision: pushed once if
  // the server turns out to hold no document.
  let pendingAdoption: StoredPrefs | null = null
  let pushTimer: ReturnType<typeof setTimeout> | undefined

  function apply(doc: StoredPrefs): void {
    const ivs = Array.isArray(doc.intervals)
      ? doc.intervals.filter((v) => INTERVAL_VALUES.includes(v))
      : []
    intervals.value = ivs.length ? ivs : [...DEFAULT_INTERVALS]
    Object.assign(config, mergeConfig(doc.config))
    gridCols.value =
      typeof doc.gridCols === "number" && VALID_GRID_COLS.includes(doc.gridCols)
        ? doc.gridCols
        : DEFAULT_GRID_COLS
    gridInterval.value =
      typeof doc.gridInterval === "string" && INTERVAL_VALUES.includes(doc.gridInterval)
        ? doc.gridInterval
        : DEFAULT_GRID_INTERVAL
  }

  function load(): void {
    const parsed = readStorage()
    if (!parsed || typeof parsed !== "object") return
    const p = parsed as Partial<StoredPrefs>
    if (typeof p.version !== "number") return
    if (p.version === SCHEMA_VERSION) {
      apply(p as StoredPrefs)
    } else if (p.version < SCHEMA_VERSION) {
      // Old-generation cache: not rendered (the server document corrects
      // within moments) but kept verbatim for the one-time adoption push —
      // the server migrates it.
      pendingAdoption = p as StoredPrefs
    }
    // A cache from a NEWER version is ignored entirely rather than
    // half-understood.
  }

  function currentDocument(): StoredPrefs {
    return {
      version: SCHEMA_VERSION,
      intervals: intervals.value,
      config,
      gridCols: gridCols.value,
      gridInterval: gridInterval.value,
    }
  }

  function persist(): void {
    if (suppressPersist) return
    writeStorage(currentDocument())
  }

  function pushToServer(immediate = false): void {
    if (!serverSynced) return
    if (suppressPersist && !immediate) return
    if (pushTimer) clearTimeout(pushTimer)
    const fire = () => {
      pushTimer = undefined
      // Fire-and-forget: a failed save keeps the local state (and cache),
      // and the next change's save supersedes it — last write wins.
      putChartPreferences(currentDocument()).catch(() => {})
    }
    if (immediate) fire()
    else pushTimer = setTimeout(fire, 600)
  }

  async function sync(): Promise<void> {
    if (serverSynced) return
    const auth = useAuthStore()
    if (!auth.isAuthenticated) return
    try {
      const res = await getChartPreferences()
      if (res.stored) {
        serverSynced = true
        pendingAdoption = null
        suppressPersist = true
        apply(res)
        // The cache becomes the server truth for the next first paint.
        writeStorage(res)
        nextTick(() => {
          suppressPersist = false
        })
      } else if (pendingAdoption) {
        // One-time adoption: the server holds nothing and this device used
        // the pre-sync local storage — push its (possibly old-generation)
        // document verbatim; the server migrates and stores it. A rejected
        // push (a blob too old to validate) must not block sync forever:
        // sync completes without a server document and the user's next
        // edit saves the current state, adopting it effectively.
        try {
          const adopted = await putChartPreferences(pendingAdoption)
          suppressPersist = true
          apply(adopted)
          writeStorage(adopted)
          nextTick(() => {
            suppressPersist = false
          })
        } catch {
          /* adoption failed — fall through with the local state intact */
        }
        pendingAdoption = null
        serverSynced = true
      } else {
        // No server document, no local history: the in-memory defaults
        // stand and nothing is written until the user changes something.
        serverSynced = true
      }
    } catch {
      // Sync is best-effort: keep rendering from the local state and try
      // again next session.
    }
  }

  function reset(): void {
    suppressPersist = true
    intervals.value = [...DEFAULT_INTERVALS]
    Object.assign(config, defaultIndicatorConfig())
    gridCols.value = DEFAULT_GRID_COLS
    gridInterval.value = DEFAULT_GRID_INTERVAL
    removeStorage()
    // The server must follow the reset too, or the next sync would
    // resurrect the preferences the user just cleared.
    if (serverSynced) pushToServer(true)
    // Re-enable persistence only after the change-driven watchers have flushed.
    nextTick(() => {
      suppressPersist = false
    })
  }

  // Seed from the local cache before wiring up the persist watchers so the
  // initial load does not trigger a redundant write-back.
  load()

  watch(intervals, persist, { deep: true })
  watch(config, persist, { deep: true })
  watch(gridCols, persist)
  watch(gridInterval, persist)
  watch(intervals, () => pushToServer(), { deep: true })
  watch(config, () => pushToServer(), { deep: true })
  watch(gridCols, () => pushToServer())
  watch(gridInterval, () => pushToServer())

  // Sync once authenticated — covers both a session restored from a stored
  // token and a fresh login after this store was created.
  const auth = useAuthStore()
  watch(
    () => auth.isAuthenticated,
    (authed) => {
      if (authed) void sync()
    },
    { immediate: true },
  )

  return { intervals, config, gridCols, gridInterval, reset, sync }
})
