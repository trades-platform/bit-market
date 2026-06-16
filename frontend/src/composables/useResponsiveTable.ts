import { computed, type Ref } from "vue"
import { useViewportTier, type ViewportTier } from "./useViewportTier"

export type TableMode = "fill" | "scroll"

/**
 * Per-tier leaf-column count at or below which a score-matrix table fills the
 * screen without horizontal scroll. Above it, the table pins its leading
 * (code) column and horizontally scrolls the score grid. Legibility-first:
 * exceeding the threshold switches to scroll rather than shrinking cells.
 *
 * Tunable — validated against the narrowest realistic device widths.
 */
export const FILL_THRESHOLD: Record<ViewportTier, number> = {
  phone: 5,
  tablet: 8,
  desktop: 18,
}

/** Class bindings a screening table applies for the active responsive mode. */
export interface ResponsiveTable {
  tier: Ref<ViewportTier>
  mode: Ref<TableMode>
  /** Applied to the `<table>` element. */
  tableClass: Ref<string>
  /** Applied to the leading column's header cell(s). */
  firstColHeadClass: Ref<string>
  /** Applied to the leading column's body cell. */
  firstColCellClass: Ref<string>
  /** Tightens cell padding in fill mode so columns share the width comfortably. */
  cellPadClass: Ref<string>
}

// Sticky leading column: solid background masks scrolled scores, and a right
// box-shadow divides it from the grid (stays above scrolled content).
const STICKY_HEAD = "sticky left-0 z-20 bg-gray-50 shadow-[2px_0_3px_-1px_rgba(0,0,0,0.08)]"
const STICKY_CELL = "sticky left-0 z-10 bg-white shadow-[2px_0_3px_-1px_rgba(0,0,0,0.08)]"

/**
 * Adaptive screening-table behavior: combines the reactive viewport tier with a
 * table's (dynamic) leaf-column count to choose between fill and pinned-scroll
 * modes, returning the class bindings each mode needs. Shared by every
 * screening view so thresholds and behavior stay consistent.
 */
export function useResponsiveTable(leafCount: Ref<number>): ResponsiveTable {
  const tier = useViewportTier()

  const mode = computed<TableMode>(() =>
    leafCount.value <= FILL_THRESHOLD[tier.value] ? "fill" : "scroll",
  )

  // Fill mode lets columns share the available width (no forced min-width);
  // scroll mode restores a legible min-width so numbers never get crushed.
  const tableClass = computed(() =>
    mode.value === "scroll" ? "min-w-[640px]" : "",
  )
  const firstColHeadClass = computed(() =>
    mode.value === "scroll" ? STICKY_HEAD : "",
  )
  const firstColCellClass = computed(() =>
    mode.value === "scroll" ? STICKY_CELL : "",
  )

  // Fill mode squeezes every column into the viewport, so trim horizontal
  // padding to keep cells legible; scroll mode keeps the table's own padding.
  const cellPadClass = computed(() =>
    mode.value === "fill" ? "[&_th]:px-2 [&_td]:px-2" : "",
  )

  return { tier, mode, tableClass, firstColHeadClass, firstColCellClass, cellPadClass }
}
