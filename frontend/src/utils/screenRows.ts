/** Combining per-column (leaf) screening outcomes into the visible rows. */

/** One completed leaf request: what hit, and what could not be evaluated. */
export interface LeafOutcome<V> {
  /** code -> hit payload, for codes that were evaluated and matched. */
  hits: Map<string, V>
  /** Codes the backend reported as skipped for this leaf's frequency. */
  skipped: Set<string>
}

/**
 * Apply the AND filter across every completed leaf, keeping each leaf's hit.
 *
 * A code passes a leaf when it hit there, and is *excused* when the backend
 * skipped it — skipping means "could not evaluate" (no data, or not enough
 * history for the indicator's warm-up at that frequency), which is not evidence
 * against the condition. Treating a skip as a failure dropped the instrument's
 * entire row as soon as one frequency lacked data: an ETF listed two years ago
 * has plenty of daily bars but no weekly warm-up window, so its daily columns
 * disappeared along with the weekly one. An excused leaf simply contributes no
 * entry, which the table renders as an empty cell.
 *
 * A code skipped in *every* leaf never enters the candidate set (it is nowhere
 * a hit), so instruments without any usable data still stay out of the table.
 */
export function andFilterLeafHits<V>(
  keys: string[],
  outcomes: Map<string, LeafOutcome<V>>,
): { code: string; hits: Record<string, V> }[] {
  const completed = keys.filter((key) => outcomes.has(key))
  if (!completed.length) return []

  // Candidates in first-seen order, so the leading leaf's ranking still drives
  // the initial row order.
  const candidates: string[] = []
  const seen = new Set<string>()
  for (const key of completed) {
    for (const code of outcomes.get(key)!.hits.keys()) {
      if (seen.has(code)) continue
      seen.add(code)
      candidates.push(code)
    }
  }

  const out: { code: string; hits: Record<string, V> }[] = []
  for (const code of candidates) {
    const hits: Record<string, V> = {}
    let passes = true
    for (const key of completed) {
      const outcome = outcomes.get(key)!
      const hit = outcome.hits.get(code)
      if (hit !== undefined) hits[key] = hit
      else if (!outcome.skipped.has(code)) {
        passes = false
        break
      }
    }
    if (passes) out.push({ code, hits })
  }
  return out
}
