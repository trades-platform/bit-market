import { computed, ref, watch } from "vue"

// Persisted like useScreeningStrategies: a single localStorage key holding both
// column choices. Default ON for both — only an explicit off choice is stored,
// so a first-time user gets quotes.
const STORAGE_KEY = "screening.liveQuoteColumns"
// The key this replaced, when the two columns shared one on/off switch. Read
// once so an existing user's "off" choice survives the split.
const LEGACY_KEY = "screening.liveQuotes"

function initialColumns(): { chg: boolean; price: boolean } {
  const raw = localStorage.getItem(STORAGE_KEY)
  if (raw) {
    try {
      const saved = JSON.parse(raw) as { chg?: unknown; price?: unknown }
      return { chg: saved.chg !== false, price: saved.price !== false }
    } catch {
      // Corrupt value: fall through to the legacy key / defaults.
    }
  }
  const legacyOn = localStorage.getItem(LEGACY_KEY) !== "0"
  return { chg: legacyOn, price: legacyOn }
}

// Module-level singletons so every screening view observes and updates the same
// choices (a shared control, not per-view).
const initial = initialColumns()
const showChange = ref(initial.chg)
const showPrice = ref(initial.price)

watch([showChange, showPrice], ([chg, price]) => {
  localStorage.setItem(STORAGE_KEY, JSON.stringify({ chg, price }))
})

// One request carries both fields, so the fetch is gated on either column being
// visible; which of them to render is decided per column in the views.
const enabled = computed(() => showChange.value || showPrice.value)

/**
 * Shared, persisted "show latest quote in screened results" choices (default on).
 *
 * The returned refs are module singletons: toggling in one screening view is
 * reflected in the others, and the choice survives reload/navigation.
 * `enabled` is derived — true while either column is shown — and is what gates
 * the quote request; `showChange` / `showPrice` drive the columns themselves.
 */
export function useLiveQuoteToggle() {
  return { enabled, showChange, showPrice }
}
