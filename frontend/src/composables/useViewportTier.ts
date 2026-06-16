import { onMounted, onUnmounted, ref, type Ref } from "vue"

export type ViewportTier = "phone" | "tablet" | "desktop"

/** Tailwind-aligned tier breakpoints (min-width, px). */
const TABLET_MIN = 640 // Tailwind `sm`
const DESKTOP_MIN = 1024 // Tailwind `lg`

function currentTier(): ViewportTier {
  if (typeof window === "undefined") return "desktop"
  const w = window.innerWidth
  if (w >= DESKTOP_MIN) return "desktop"
  if (w >= TABLET_MIN) return "tablet"
  return "phone"
}

export { currentTier }

/**
 * Reactive viewport tier (`phone` <640, `tablet` 640–1024, `desktop` ≥1024),
 * driven by `matchMedia` so it updates on resize/rotation. Listeners are
 * registered on mount and cleaned up on unmount.
 */
export function useViewportTier(): Ref<ViewportTier> {
  const tier = ref<ViewportTier>(currentTier())

  let queries: MediaQueryList[] = []
  const update = () => {
    tier.value = currentTier()
  }

  onMounted(() => {
    if (typeof window === "undefined" || !window.matchMedia) return
    queries = [
      window.matchMedia(`(min-width: ${TABLET_MIN}px)`),
      window.matchMedia(`(min-width: ${DESKTOP_MIN}px)`),
    ]
    for (const q of queries) q.addEventListener("change", update)
    update()
  })

  onUnmounted(() => {
    for (const q of queries) q.removeEventListener("change", update)
    queries = []
  })

  return tier
}
