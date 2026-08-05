import { watch, type Ref } from "vue"

import { useLiveQuoteToggle } from "./useLiveQuoteToggle"
import { useLiveQuotes, type MarketResolver, type QuotableRow } from "./useLiveQuotes"

/**
 * Fetch quotes when a quote column is switched on after a screen has finished.
 *
 * Screens fold quotes in at the end of their run, gated on the shared toggle.
 * Without this, a user who screened with both columns off and then ticked one
 * would get a column of em-dashes and no way to fill it except re-running the
 * whole screen — and the checkboxes live inside the screening dialog, so that
 * is the natural sequence to hit.
 *
 * Fires only on the transition into "some column visible": a request carries
 * both fields, so ticking the second column needs no refetch. *market* is a
 * getter because several views resolve it reactively (an ETF's constituents
 * infer it from code shape, the stock view follows its market picker).
 */
export function useLiveQuoteRefetch<T extends QuotableRow>(
  rows: Ref<T[]>,
  market: () => MarketResolver,
  busy: Ref<boolean>,
): void {
  const { enabled } = useLiveQuoteToggle()
  const { loadQuotes } = useLiveQuotes()
  watch(enabled, (on) => {
    // A screen in flight folds quotes in itself when it finishes.
    if (on && !busy.value && rows.value.length) {
      void loadQuotes(rows, market())
    }
  })
}
