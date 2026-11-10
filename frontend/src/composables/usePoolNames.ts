import { onBeforeUnmount, shallowReactive } from "vue"
import type { InstrumentType } from "../api/instruments"
import { type PoolEntry, resolvePoolNames } from "../api/strategies"

/**
 * Display names for strategy pool entries. Names are presentation only: they never enter
 * `pool_codes`, which stays `{type, code}`.
 *
 * One cache for the whole app, keyed by `type:code`, so a code is looked up once however often the
 * editor opens. Names that are already known (preset pool, group import, search pick, manual add)
 * are written straight in with {@link rememberName}; the rest go to `POST /strategies/pool-names` in
 * batches, each code at most once at a time.
 */
export type PoolNameState =
  | { status: "ok"; name: string }
  | { status: "loading" }
  /** Resolved: nothing knows this code's name. */
  | { status: "missing" }
  /** The lookup failed (network/server); shown as unknown, retried by a later editor mount. */
  | { status: "error" }

const BATCH = 200
const states = shallowReactive(new Map<string, PoolNameState>())
const inflight = new Set<string>()

function keyOf(type: InstrumentType | string, code: string): string {
  return `${type}:${code}`
}

/** The cached state of an entry's name, if any. */
export function poolNameState(type: InstrumentType | string, code: string): PoolNameState | undefined {
  return states.get(keyOf(type, code))
}

/** Record a name already known locally; a blank name is ignored (it says nothing). */
export function rememberName(type: InstrumentType | string, code: string, name: string | null | undefined): void {
  const value = name?.trim()
  if (value) states.set(keyOf(type, code), { status: "ok", name: value })
}

/**
 * Resolve the names of entries the cache does not know yet. Call from a component's setup: its
 * pending requests are aborted when it unmounts (their codes are left unresolved, for the next
 * mount to retry). A failure marks the codes `error` and is not retried within the same mount.
 */
export function usePoolNames() {
  const controllers = new Set<AbortController>()
  const failedHere = new Set<string>()

  onBeforeUnmount(() => {
    for (const controller of controllers) controller.abort()
  })

  async function resolveBatch(batch: PoolEntry[]): Promise<void> {
    const keys = batch.map((e) => keyOf(e.type, e.code))
    for (const key of keys) {
      inflight.add(key)
      states.set(key, { status: "loading" })
    }
    const controller = new AbortController()
    controllers.add(controller)
    try {
      const rows = await resolvePoolNames(batch, controller.signal)
      const names = new Map(rows.map((r) => [keyOf(r.type, r.code), r.name]))
      for (const key of keys) {
        // A name remembered meanwhile (e.g. the user picked the code from search) wins.
        if (states.get(key)?.status !== "loading") continue
        const name = names.get(key)?.trim()
        states.set(key, name ? { status: "ok", name } : { status: "missing" })
      }
    } catch {
      for (const key of keys) {
        if (states.get(key)?.status !== "loading") continue
        if (controller.signal.aborted) {
          states.delete(key)
        } else {
          states.set(key, { status: "error" })
          failedHere.add(key)
        }
      }
    } finally {
      for (const key of keys) inflight.delete(key)
      controllers.delete(controller)
    }
  }

  /** Look up every entry whose name is not known yet (deduplicated, in batches). */
  async function resolveNames(entries: readonly PoolEntry[]): Promise<void> {
    const todo: PoolEntry[] = []
    const seen = new Set<string>()
    for (const entry of entries) {
      const key = keyOf(entry.type, entry.code)
      if (seen.has(key)) continue
      seen.add(key)
      const state = states.get(key)
      if (state && state.status !== "error") continue
      if (state?.status === "error" && failedHere.has(key)) continue
      if (inflight.has(key)) continue
      todo.push({ type: entry.type, code: entry.code })
    }
    const batches: Promise<void>[] = []
    for (let i = 0; i < todo.length; i += BATCH) batches.push(resolveBatch(todo.slice(i, i + BATCH)))
    await Promise.all(batches)
  }

  return { resolveNames }
}
