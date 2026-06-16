import client from "./client"

// Mirrors `QuoteSnapshot` / `QuoteResponse` from `app/api/market.py`. Codes that
// the backend cannot resolve are simply absent from `quotes` (never null).
export interface QuoteSnapshot {
  symbol: string
  name: string | null
  price: number | null
  change: number | null
  change_pct: number | null
  prev_close: number | null
  timestamp: string | null
}

export interface QuoteResponse {
  quotes: Record<string, QuoteSnapshot>
}

// `paramsSerializer.indexes: null` serializes the codes array as repeated query
// params (`symbols=a&symbols=b`), which is what FastAPI's `list[str] = Query(...)`
// expects — axios's default (`symbols[]=a`) would not parse.
export async function fetchQuote(
  codes: string[],
  market: string,
  signal?: AbortSignal,
): Promise<QuoteResponse> {
  const { data } = await client.get<QuoteResponse>("/market/quote", {
    params: { symbols: codes, market },
    paramsSerializer: { indexes: null },
    signal,
  })
  return data
}
