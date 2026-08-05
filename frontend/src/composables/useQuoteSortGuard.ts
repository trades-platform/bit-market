import { watch, type Ref } from "vue"

import { defaultScreenSortDirection } from "../utils/screenScore"
import { useLiveQuoteToggle } from "./useLiveQuoteToggle"

// Synthetic sort keys for the two quote columns, mirroring the literals the
// screening views use in their comparators and column headers.
const QUOTE_SORT_KEYS = new Set(["__chg", "__price"])

/** The fields this guard needs off a leaf column; every view's type has them. */
interface SortableColumn {
  key: string
  screener: string
  params: Record<string, unknown>
}

/**
 * Drop a quote-column sort when the live-quote columns are hidden.
 *
 * The 涨跌幅 / 价格 headers only render while the shared toggle is on, but the
 * sort state outlives them: turning the toggle off left the table still ordered
 * by `changePct` with no header indicating it, so the row order looked
 * arbitrary and could not be restored except by sorting on something else.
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
  const { enabled } = useLiveQuoteToggle()
  watch(enabled, (on) => {
    if (on || !QUOTE_SORT_KEYS.has(sortKey.value)) return
    const first = columns.value[0]
    sortKey.value = first?.key ?? ""
    sortDir.value = first
      ? defaultScreenSortDirection(first.screener, first.params)
      : "desc"
  })
}
