import { computed, ref, watch, type Ref } from "vue"

/**
 * Row multi-select for screening result tables, keyed by instrument code.
 *
 * Selection is a `Set<code>` so it survives re-sorting the same result set
 * (the rows keep their codes). When the underlying rows change (a fresh screen
 * run), codes that are no longer present are pruned so counts and "select all"
 * stay consistent, while codes that remain keep their checked state.
 */
export function useRowSelection<T extends { code: string }>(rows: Ref<readonly T[]>) {
  const selectedCodes = ref<Set<string>>(new Set())

  const isSelected = (code: string): boolean => selectedCodes.value.has(code)

  function toggle(code: string): void {
    const next = new Set(selectedCodes.value)
    if (next.has(code)) next.delete(code)
    else next.add(code)
    selectedCodes.value = next
  }

  const allSelected = computed(
    () => rows.value.length > 0 && rows.value.every((r) => selectedCodes.value.has(r.code)),
  )

  function toggleAll(): void {
    selectedCodes.value = allSelected.value ? new Set() : new Set(rows.value.map((r) => r.code))
  }

  function clear(): void {
    selectedCodes.value = new Set()
  }

  const selectedItems = computed(() => rows.value.filter((r) => selectedCodes.value.has(r.code)))

  // Prune codes that dropped out of the result set on a new screen run.
  watch(
    () => rows.value.map((r) => r.code).join("\u0000"),
    () => {
      const present = new Set(rows.value.map((r) => r.code))
      let changed = false
      const next = new Set<string>()
      for (const c of selectedCodes.value) {
        if (present.has(c)) next.add(c)
        else changed = true
      }
      if (changed) selectedCodes.value = next
    },
  )

  return { selectedCodes, isSelected, toggle, allSelected, toggleAll, clear, selectedItems }
}
