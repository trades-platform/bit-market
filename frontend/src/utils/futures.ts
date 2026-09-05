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

/** CFFEX stock-index varieties: their RS benchmarks are the parent equity
 * indices (IF→沪深300, IH→上证50…), so they belong to the equity family. */
const STOCK_INDEX_VARIETIES = new Set(["IF", "IH", "IC", "IM"])

/** Variety family of a futures code for benchmark scoping: stock-index
 * varieties vs everything else (commodities; bonds carry no RS). Mirrors
 * the backend's exact variety-segment match — leading letters,
 * case-insensitive, so TA (PTA) is never a stock index. */
export function futuresVarietyFamily(code: string): "stock_index" | "other" {
  const variety = (code.match(/^[A-Za-z]+/)?.[0] ?? "").toUpperCase()
  return STOCK_INDEX_VARIETIES.has(variety) ? "stock_index" : "other"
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
