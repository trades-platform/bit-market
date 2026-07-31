import { ref, watch } from "vue"

// Persisted like useScreeningStrategies: a single localStorage key. Default ON —
// only an explicit off choice is stored, so a first-time user gets quotes.
const STORAGE_KEY = "screening.liveQuotes"

function initialEnabled(): boolean {
  return localStorage.getItem(STORAGE_KEY) !== "0"
}

// Module-level singleton so every screening view observes and updates the same
// toggle state (a shared control, not per-view).
const enabled = ref(initialEnabled())

watch(enabled, (on) => {
  localStorage.setItem(STORAGE_KEY, on ? "1" : "0")
})

/**
 * Shared, persisted "show latest price in screened results" toggle (default on).
 *
 * The returned `enabled` ref is a module singleton: toggling it in one screening
 * view is reflected in the others, and the choice survives reload/navigation.
 */
export function useLiveQuoteToggle() {
  return { enabled }
}
