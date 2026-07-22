import { computed, type Ref } from "vue"

/**
 * Minimal fixed-height row windowing for a scrollable table body — no dependency.
 *
 * Given the full row list, a fixed row height, and reactive scroll/viewport
 * measurements, it returns the slice of rows to render plus top/bottom spacer
 * heights so the scrollbar still spans the full list. The caller renders a top
 * spacer row of ``padTop`` px, the ``visible`` rows, then a bottom spacer of
 * ``padBottom`` px, and updates ``scrollTop`` / ``viewportHeight`` from the
 * scroll container.
 */
export function useVirtualRows<T>(
  rows: Ref<T[]>,
  scrollTop: Ref<number>,
  viewportHeight: Ref<number>,
  rowHeight: number,
  overscan = 8,
) {
  const total = computed(() => rows.value.length)

  const start = computed(() =>
    Math.max(0, Math.floor(scrollTop.value / rowHeight) - overscan),
  )
  const visibleCount = computed(() =>
    Math.ceil((viewportHeight.value || 0) / rowHeight) + overscan * 2,
  )
  const end = computed(() => Math.min(total.value, start.value + visibleCount.value))

  const visible = computed(() => rows.value.slice(start.value, end.value))
  const padTop = computed(() => start.value * rowHeight)
  const padBottom = computed(() => Math.max(0, (total.value - end.value) * rowHeight))

  return { visible, padTop, padBottom, start, end }
}
