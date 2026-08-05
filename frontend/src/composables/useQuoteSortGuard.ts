import { watch, type Ref } from "vue"

import { defaultScreenSortDirection } from "../utils/screenScore"
import { useLiveQuoteToggle } from "./useLiveQuoteToggle"

// Synthetic sort keys for the two quote columns, mirroring the literals the
// screening views use in their comparators and column headers.
const CHANGE_KEY = "__chg"
const PRICE_KEY = "__price"

/** The fields this guard needs off a leaf column; every view's type has them. */
interface SortableColumn {
  key: string
  screener: string
  params: Record<string, unknown>
}

/**
 * Drop a quote-column sort when that column is hidden.
 *
 * Each quote header only renders while its own checkbox is on, but the sort
 * state outlives it: switching a column off left the table still ordered by a
 * field with no header indicating it, so the row order looked arbitrary and
 * could not be restored except by sorting on something else.
 *
 * Falls back to the first indicator column, resetting the direction the same
 * way each view's `toggleSort` does, so the outcome is identical to the user
 * clicking that header. With no columns at all (a view listing without any
 * screening conditions) the key clears, restoring the unsorted order.
 */
export function useQuoteSortGuard(
  sortKey: Ref<string>,
  sortDir: Ref<"desc" | "asc">,
  columns: Ref<SortableColumn[]>,
): void {
  const { showChange, showPrice } = useLiveQuoteToggle()

  function fallBack() {
    const first = columns.value[0]
    sortKey.value = first?.key ?? ""
    sortDir.value = first
      ? defaultScreenSortDirection(first.screener, first.params)
      : "desc"
  }

  watch(showChange, (on) => {
    if (!on && sortKey.value === CHANGE_KEY) fallBack()
  })
  watch(showPrice, (on) => {
    if (!on && sortKey.value === PRICE_KEY) fallBack()
  })
}
