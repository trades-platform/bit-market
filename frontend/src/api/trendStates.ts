import client from "./client"
import type { InstrumentType } from "./instruments"

export type TrendTimeframe = "2h" | "1d" | "1w" | "1M"

export interface TrendStateItem {
  type: InstrumentType
  code: string
  name: string
  as_of: string
  streak_2h: number | null
  streak_1d: number | null
  streak_1w: number | null
  streak_1m: number | null
  s_2h: number | null
  s_1d: number | null
  s_1w: number | null
  s_1m: number | null
  ma20_2h: number | null
  ma20_1d: number | null
  ma20_1w: number | null
  ma20_1m: number | null
  ma60_2h: number | null
  ma60_1d: number | null
  ma60_1w: number | null
  ma60_1m: number | null
}

export interface TrendStateResponse {
  count: number
  results: TrendStateItem[]
}

export interface TrendStateQuery {
  // Coarse scope; sorting / streak-range / group filtering are done client-side.
  type?: InstrumentType
}

export async function listTrendStates(
  query: TrendStateQuery = {},
): Promise<TrendStateResponse> {
  const params: Record<string, string> = {}
  if (query.type) params.type = query.type
  const { data } = await client.get<TrendStateResponse>("/trend-states", { params })
  return data
}
