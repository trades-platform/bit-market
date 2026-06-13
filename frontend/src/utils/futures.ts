/** Classify a futures instrument code by its suffix convention. */
export type FuturesCategory = "main" | "index" | "continuous"

export function classifyFutures(code: string): FuturesCategory {
  if (code.endsWith("8888")) return "index"
  if (code.endsWith("9999")) return "continuous"
  return "main"
}

/** Map a futures code to its nanhua market domain for K-line requests. */
export function futuresMarket(code: string): string {
  switch (classifyFutures(code)) {
    case "index":
      return "cn_future_index"
    case "continuous":
      return "cn_future_continuous"
    default:
      return "cn_future_main"
  }
}

export function classifyLabel(code: string): string {
  switch (classifyFutures(code)) {
    case "index":
      return "期货指数"
    case "continuous":
      return "主力连续"
    default:
      return "主力合约"
  }
}

export function classifyColor(tag: string): string {
  switch (tag) {
    case "期货指数":
      return "bg-purple-100 text-purple-700"
    case "主力连续":
      return "bg-amber-100 text-amber-700"
    default:
      return "bg-blue-100 text-blue-700"
  }
}
