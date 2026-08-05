import { type Ref } from "vue"

import { fetchQuote } from "../api/quote"

/** A screening row that can carry a folded-in latest quote. */
export interface QuotableRow {
  code: string
  price?: number | null
  changePct?: number | null
}

// Resolve a row's market domain: a constant for equities, or per-code (futures
// contracts route to different cn_future_* domains).
export type MarketResolver = string | ((code: string) => string)

// Keep each GET's query string bounded, cap the parallel fan-out, and skip very
// large universes so the batch never bursts past the provider's rate limit.
const CHUNK = 100
const MAX_CONCURRENT = 4
const MAX_ROWS = 500

/**
 * Fold the latest quote (price + change%) onto screening rows, in place.
 *
 * A one-shot batch snapshot: codes are grouped by market domain (so futures
 * contracts hit their own cn_future_* backend), chunked, fetched with a small
 * concurrency cap, and skipped entirely past a >500-row guard. Best-effort — a
 * failed chunk leaves those rows without a quote. No polling and no caching:
 * callers invoke `loadQuotes` once per run, and *when* to call it (gated on the
 * shared toggle) is the caller's decision.
 */
export function useLiveQuotes() {
  async function loadQuotes<T extends QuotableRow>(
    rows: Ref<T[]>,
    market: MarketResolver,
  ): Promise<void> {
    const list = rows.value
    if (list.length === 0 || list.length > MAX_ROWS) return
    const byCode = new Map(list.map((r) => [r.code, r]))
    const resolve = typeof market === "function" ? market : () => market
    // Group codes by domain, then split each domain into query-string-safe chunks.
    const byMarket = new Map<string, string[]>()
    for (const r of list) {
      const m = resolve(r.code)
      const arr = byMarket.get(m)
      if (arr) arr.push(r.code)
      else byMarket.set(m, [r.code])
    }
    const jobs: { market: string; codes: string[] }[] = []
    for (const [m, codes] of byMarket) {
      for (let i = 0; i < codes.length; i += CHUNK) {
        jobs.push({ market: m, codes: codes.slice(i, i + CHUNK) })
      }
    }
    let cursor = 0
    const worker = async () => {
      while (cursor < jobs.length) {
        const job = jobs[cursor++]
        try {
          const { quotes } = await fetchQuote(job.codes, job.market)
          for (const [code, snap] of Object.entries(quotes)) {
            const row = byCode.get(code)
            if (row) {
              row.price = snap.price
              row.changePct = snap.change_pct
            }
          }
          // Nudge reactivity as each chunk lands (rows are mutated in place).
          rows.value = [...rows.value]
        } catch {
          // Best-effort: leave un-fetched rows without a quote.
        }
      }
    }
    await Promise.all(
      Array.from({ length: Math.min(MAX_CONCURRENT, jobs.length) }, worker),
    )
  }
  return { loadQuotes }
}
