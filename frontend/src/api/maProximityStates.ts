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
  count: number
  results: MaProximityItem[]
}

export interface MaProximityQuery {
  // Coarse scope; target/band/side/angle/order are applied client-side.
  timeframe?: MaProximityTimeframe
  type?: InstrumentType
}

export async function listMaProximityStates(
  query: MaProximityQuery = {},
): Promise<MaProximityResponse> {
  const params: Record<string, string> = {}
  if (query.timeframe) params.timeframe = query.timeframe
  if (query.type) params.type = query.type
  const { data } = await client.get<MaProximityResponse>("/ma-proximity-states", { params })
  return data
}
