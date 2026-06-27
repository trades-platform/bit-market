/**
 * Mobile browsers undercount the viewport. `100vh` — and even `100dvh` on some
 * in-app WebViews (WeChat, UC, Quark, older Android WebView) — bakes in the
 * address bar / system navigation bar, so a full-height app shell ends up with
 * its bottom slice buried behind them and bottom buttons become unreachable.
 *
 * Fix: measure the *actually visible* height (`visualViewport.height`, falling
 * back to `innerHeight`) and expose it as the CSS variable `--app-height`,
 * re-measured on every resize / scroll-end / interaction. Layouts then use
 * `height: var(--app-height)` instead of any `vh` unit, so the shell always
 * fits what's truly on screen — on every engine, with or without `dvh` support.
 */
function update(): void {
  const height = window.visualViewport?.height ?? window.innerHeight
  document.documentElement.style.setProperty("--app-height", `${height}px`)
}

/** Wire up the listeners once at app start. Idempotent and SSR-safe. */
export function setupAppHeight(): void {
  if (typeof window === "undefined") return
  update()
  window.addEventListener("resize", update, { passive: true })
  window.addEventListener("orientationchange", update)
  // visualViewport fires on mobile address-bar show/hide (and pinch-zoom),
  // which the plain `resize` event misses on iOS Safari.
  window.visualViewport?.addEventListener("resize", update)
  window.visualViewport?.addEventListener("scrollend", update)
}
