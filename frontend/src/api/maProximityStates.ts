import client from "./client"
import type { InstrumentType } from "./instruments"

export type MaProximityTimeframe = "2h" | "1d" | "1w" | "1M"
export type MaProximityTarget = "ma20" | "ma60"
export type MaProximitySide = "above" | "below" | "any"

export interface MaProximityItem {
  type: InstrumentType
  code: string
  name: string
  as_of: string
  close: number
  ma20: number | null
  ma60: number | null
  ma20_angle: number | null
  ma60_angle: number | null
  dist_ma20: number | null
  dist_ma60: number | null
  conv_ma20: number
  conv_ma60: number
}

export interface MaProximityResponse {
  timeframe: string
  target: string
  count: number
  results: MaProximityItem[]
}

export interface MaProximityQuery {
  timeframe?: MaProximityTimeframe
  target?: MaProximityTarget
  type?: InstrumentType
  band?: number
  min_conv?: number
  min_angle?: number
  max_angle?: number
  side?: MaProximitySide
  order?: "asc" | "desc"
}

export async function listMaProximityStates(
  query: MaProximityQuery = {},
): Promise<MaProximityResponse> {
  const params: Record<string, string | number> = {}
  if (query.timeframe) params.timeframe = query.timeframe
  if (query.target) params.target = query.target
  if (query.type) params.type = query.type
  if (query.band !== undefined) params.band = query.band
  if (query.min_conv !== undefined) params.min_conv = query.min_conv
  if (query.min_angle !== undefined) params.min_angle = query.min_angle
  if (query.max_angle !== undefined) params.max_angle = query.max_angle
  if (query.side) params.side = query.side
  if (query.order) params.order = query.order
  const { data } = await client.get<MaProximityResponse>("/ma-proximity-states", { params })
  return data
}
