import { defineStore } from "pinia"
import { ref } from "vue"

// Session-only most-recently-used ordering for the in-chart group-assign
// control. Deliberately in-memory: it is NOT persisted to localStorage and NOT
// synced to the server, so it resets on reload — matching the requirement that
// the ordering is frontend, session-scoped only. Group ids are globally unique,
// so a single flat list works across instrument types (a popover filters by
// type, so other-type ids simply never appear).
export const useGroupRecentsStore = defineStore("groupRecents", () => {
  // Most-recently-used first.
  const recentGroupIds = ref<number[]>([])

  // Record that a group was just used (assigned to). Moves it to the front,
  // de-duplicating any earlier occurrence.
  function noteUsed(groupId: number): void {
    recentGroupIds.value = [
      groupId,
      ...recentGroupIds.value.filter((id) => id !== groupId),
    ]
  }

  // Rank of a group in the MRU list; not-yet-used groups sort after all used
  // ones (Infinity). Smaller = more recently used.
  function rank(groupId: number): number {
    const idx = recentGroupIds.value.indexOf(groupId)
    return idx === -1 ? Number.POSITIVE_INFINITY : idx
  }

  return { recentGroupIds, noteUsed, rank }
})
