import { type InjectionKey, inject, onBeforeUnmount, provide, shallowReactive, shallowRef, watch } from "vue"
import type { InstrumentType } from "../api/instruments"
import { type PoolEntry, type PoolEntryName, resolvePoolNames } from "../api/strategies"
import { useAuthStore } from "../stores/auth"

/**
 * Display names for strategy pool entries. Names are presentation only: they are never stored
 * (a pool member stays `{type, code}`).
 *
 * One cache per signed-in session (the names come partly from that user's own catalog), keyed by
 * `type:code`, bounded to {@link CAPACITY} entries. Names already known (an imported preset pool or
 * group, a picked candidate, a manual add) are written straight in with {@link rememberName}; the
 * rest go to `POST /strategies/pool-names` in batches, each code in at most one request at a time.
 * A request in flight is shared: every consumer that wants one of its codes holds a reference, and
 * it is aborted only when the last of them unmounts. Signing out or in starts a fresh session: the
 * old one's requests are aborted and their late answers dropped. Every other asynchronous source
 * captures {@link currentPoolNamesSession} when it starts and hands it to {@link rememberName},
 * which drops the name if that session is no longer the current one.
 */
export type PoolNameState =
  | { status: "ok"; name: string }
  | { status: "loading" }
  /** Resolved: nothing knows this code's name. */
  | { status: "missing" }
  /** The server rejects the code itself (blank / too long). */
  | { status: "invalid" }
  /** Temporarily unknown (lookup busy, timed out or failed): asked again on a later mount. */
  | { status: "unavailable" }

const CAPACITY = 2000
const BATCH = 200

interface Batch {
  controller: AbortController
  consumers: number
  done: Promise<void>
}

/** A sign-in session as seen by callers: compare it, hand it back to {@link rememberName}. */
export type PoolNamesSession = object

interface Session {
  identity: string
  states: Map<string, PoolNameState>
  pending: Map<string, Batch>
}

function newSession(identity: string): Session {
  return { identity, states: shallowReactive(new Map()), pending: new Map() }
}

const session = shallowRef<Session>(newSession("\u0000none"))

function keyOf(type: InstrumentType | string, code: string): string {
  return `${type}:${code}`
}

/** The current session, replaced (old requests aborted) when the signed-in identity changed. */
function syncSession(): Session {
  const auth = useAuthStore()
  const identity = `${auth.username ?? ""}\u0000${auth.accessToken ?? ""}`
  if (session.value.identity !== identity) {
    for (const batch of new Set(session.value.pending.values())) batch.controller.abort()
    session.value = newSession(identity)
  }
  return session.value
}

/** Write a state, newest last; beyond {@link CAPACITY} the oldest settled entries are dropped. */
function put(s: Session, key: string, state: PoolNameState): void {
  s.states.delete(key)
  s.states.set(key, state)
  if (s.states.size <= CAPACITY) return
  for (const [k, v] of s.states) {
    if (s.states.size <= CAPACITY) break
    if (v.status !== "loading") s.states.delete(k)
  }
}

function stateOf(row: PoolEntryName | undefined): PoolNameState {
  const name = row?.name?.trim()
  if (!row) return { status: "unavailable" }
  if (row.status === "unavailable") return { status: "unavailable" }
  if (row.status === "invalid") return { status: "invalid" }
  return name ? { status: "ok", name } : { status: "missing" }
}

/** The cached state of an entry's name in the current session, if any (reactive). */
export function poolNameState(type: InstrumentType | string, code: string): PoolNameState | undefined {
  return session.value.states.get(keyOf(type, code))
}

/** An opaque value that changes whenever a new session (sign-in) starts; for watch sources. */
export function poolNamesSession(): object {
  return session.value
}

/** The session now signed in: capture it before an asynchronous name source starts. */
export function currentPoolNamesSession(): PoolNamesSession {
  return syncSession()
}

/** Whether `origin` (from {@link currentPoolNamesSession}) is still the signed-in session. */
export function isCurrentPoolNamesSession(origin: PoolNamesSession): boolean {
  return syncSession() === origin
}

/**
 * Record a name already known locally, learnt in session `origin`: dropped when another session has
 * started since (a late answer must never land in the next user's cache). A blank name is ignored.
 * `weak`: a fallback label (e.g. a preset pool's) that never replaces a name already cached or being
 * looked up.
 */
export function rememberName(
  origin: PoolNamesSession,
  type: InstrumentType | string,
  code: string,
  name: string | null | undefined,
  options: { weak?: boolean } = {},
): void {
  const value = name?.trim()
  const s = syncSession()
  if (!value || s !== origin) return
  const key = keyOf(type, code)
  const status = s.states.get(key)?.status
  if (options.weak && (status === "ok" || status === "loading")) return
  put(s, key, { status: "ok", name: value })
}

export interface PoolNames {
  resolveNames: (entries: readonly PoolEntry[]) => Promise<void>
  lookupName: (entry: PoolEntry) => Promise<PoolNameState | undefined>
}

const SHARED: InjectionKey<PoolNames> = Symbol("poolNames")

/**
 * Resolve names for a component. Call from setup: the component counts as a consumer of the
 * requests it starts or joins until it unmounts. A temporarily unavailable name is asked again at
 * most once per mount (so reopening the editor retries it); `missing` / `invalid` are settled.
 * `share`: descendants calling {@link useInheritedPoolNames} use this same consumer, so the whole
 * editor asks an unavailable name at most once per mount.
 */
export function usePoolNames(options: { share?: boolean } = {}): PoolNames {
  const auth = useAuthStore()
  syncSession()
  watch(() => [auth.username, auth.accessToken], () => syncSession())

  const held = new Set<Batch>()
  const askedHere = new Set<string>()
  /** Unmounted: start and join nothing more (other consumers keep what they still need). */
  let disposed = false

  function join(batch: Batch): void {
    if (disposed || held.has(batch)) return
    held.add(batch)
    batch.consumers += 1
    // A finished batch needs no holder: let go so a long-mounted editor does not pile them up.
    void batch.done.finally(() => {
      if (held.delete(batch)) batch.consumers -= 1
    })
  }

  onBeforeUnmount(() => {
    disposed = true
    for (const batch of held) {
      batch.consumers -= 1
      if (batch.consumers <= 0) batch.controller.abort()
    }
    held.clear()
  })

  function startBatch(s: Session, entries: PoolEntry[]): Batch {
    const keys = entries.map((e) => keyOf(e.type, e.code))
    const controller = new AbortController()
    const batch: Batch = { controller, consumers: 0, done: Promise.resolve() }
    for (const key of keys) {
      put(s, key, { status: "loading" })
      s.pending.set(key, batch)
    }
    batch.done = (async () => {
      try {
        const rows = await resolvePoolNames(entries, controller.signal)
        if (session.value !== s) return // signed out meanwhile: never write into a new session
        const byKey = new Map(rows.map((r) => [keyOf(r.type, r.code), r]))
        for (const key of keys) {
          // Only the batch that owns the key settles it, and only while it is still loading: a name
          // remembered meanwhile (e.g. picked from search) wins, and no stale or duplicate answer
          // overwrites a newer one.
          if (s.pending.get(key) === batch && s.states.get(key)?.status === "loading") {
            put(s, key, stateOf(byKey.get(key)))
          }
        }
      } catch {
        if (session.value !== s) return
        for (const key of keys) {
          if (s.pending.get(key) !== batch || s.states.get(key)?.status !== "loading") continue
          // Aborted = nobody wants it any more: leave it unasked so the next consumer asks.
          if (controller.signal.aborted) s.states.delete(key)
          else put(s, key, { status: "unavailable" })
        }
      } finally {
        for (const key of keys) if (s.pending.get(key) === batch) s.pending.delete(key)
      }
    })()
    join(batch)
    return batch
  }

  /** Still worth working for: mounted, and the session it started in is still signed in. */
  const live = (s: Session) => !disposed && session.value === s

  /**
   * Look up every entry whose name is not settled yet (deduplicated; batches one at a time). Each
   * batch is re-checked when its turn comes, since others may have asked meanwhile: a code now in
   * flight is joined, one whose state changed since it was planned is left alone.
   */
  async function resolveNames(entries: readonly PoolEntry[]): Promise<void> {
    const s = syncSession()
    if (disposed) return
    const todo: { entry: PoolEntry; key: string; planned: PoolNameState | undefined }[] = []
    const waits = new Set<Promise<void>>()
    const seen = new Set<string>()
    const share = (batch: Batch) => {
      join(batch)
      waits.add(batch.done)
    }
    for (const entry of entries) {
      const key = keyOf(entry.type, entry.code)
      if (seen.has(key)) continue
      seen.add(key)
      const shared = s.pending.get(key)
      if (shared) {
        share(shared)
        continue
      }
      const state = s.states.get(key)
      if (state && state.status !== "unavailable") continue
      if (state?.status === "unavailable" && askedHere.has(key)) continue
      askedHere.add(key)
      todo.push({ entry: { type: entry.type, code: entry.code }, key, planned: state })
    }
    for (let i = 0; i < todo.length; i += BATCH) {
      if (!live(s)) return
      const batch: PoolEntry[] = []
      for (const { entry, key, planned } of todo.slice(i, i + BATCH)) {
        const shared = s.pending.get(key)
        if (shared) share(shared)
        else if (s.states.get(key) === planned) batch.push(entry)
      }
      if (batch.length) await startBatch(s, batch).done
    }
    if (live(s)) await Promise.all(waits)
  }

  /** One entry's name through the same cache and request sharing; its settled state afterwards. */
  async function lookupName(entry: PoolEntry): Promise<PoolNameState | undefined> {
    const s = syncSession()
    await resolveNames([entry])
    return live(s) ? poolNameState(entry.type, entry.code) : undefined
  }

  const api: PoolNames = { resolveNames, lookupName }
  if (options.share) provide(SHARED, api)
  return api
}

/** The nearest sharing ancestor's lookups (see {@link usePoolNames}), else this component's own. */
export function useInheritedPoolNames(): PoolNames {
  return inject(SHARED, null) ?? usePoolNames()
}
