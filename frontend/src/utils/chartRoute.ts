import type { RouteLocationRaw } from "vue-router"
import { futuresMarket } from "./futures"

/** The standalone K-line page of one instrument (opened in a new tab from tables). */
export function chartRoute(code: string, opts: { type?: string; name?: string; market?: string | null } = {}): RouteLocationRaw {
  const market = opts.market || (opts.type === "futures" ? futuresMarket(code) : "")
  return {
    name: "chart",
    params: { code },
    query: {
      ...(opts.type ? { type: opts.type } : {}),
      ...(opts.name ? { name: opts.name } : {}),
      ...(market ? { market } : {}),
    },
  }
}
