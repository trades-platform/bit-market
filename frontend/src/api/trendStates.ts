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
  timeframe: string
  count: number
  results: TrendStateItem[]
}

export interface TrendStateQuery {
  timeframe?: TrendTimeframe
  type?: InstrumentType
  group_id?: number
  min_streak?: number
  max_streak?: number
  order?: "asc" | "desc"
}

export async function listTrendStates(
  query: TrendStateQuery = {},
): Promise<TrendStateResponse> {
  const params: Record<string, string | number> = {}
  if (query.timeframe) params.timeframe = query.timeframe
  if (query.type) params.type = query.type
  if (query.group_id !== undefined) params.group_id = query.group_id
  if (query.min_streak !== undefined) params.min_streak = query.min_streak
  if (query.max_streak !== undefined) params.max_streak = query.max_streak
  if (query.order) params.order = query.order
  const { data } = await client.get<TrendStateResponse>("/trend-states", { params })
  return data
}
