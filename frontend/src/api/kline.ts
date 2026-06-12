import client from "./client"
import type { ChartPayload, IndicatorConfig, RangeStats } from "../components/chart/types"

interface IndicatorResponse {
  indicators: Record<string, (number | null)[]>
  indicator_map: Record<string, string[]>
  indicator_styles: Record<string, { color: string; width: number }>
  sub_panels: string[]
}

export async function getKline(symbol: string): Promise<ChartPayload> {
  const { data } = await client.get<ChartPayload>(`/market/kline/${symbol}`)
  return data
}

export async function getKlinePayload(
  symbol: string,
  config: IndicatorConfig,
  interval = "1d",
  start = "-1y",
): Promise<ChartPayload> {
  const { data } = await client.post<ChartPayload>(
    `/market/kline/${symbol}/payload`,
    config,
    { params: { interval, start } },
  )
  return data
}

export async function getKlineIndicators(
  symbol: string,
  config: IndicatorConfig,
  interval = "1d",
  start = "-1y",
): Promise<IndicatorResponse> {
  const { data } = await client.post<IndicatorResponse>(
    `/market/kline/${symbol}/indicators`,
    config,
    { params: { interval, start } },
  )
  return data
}

export async function analyzeKlineRange(
  symbol: string,
  range: { start: string | null; end: string | null },
): Promise<RangeStats> {
  const { data } = await client.post<RangeStats>(`/market/kline/${symbol}/analysis`, range)
  return data
}

/** URL for the static PNG endpoint (includes auth via the shared client baseURL). */
export function klineImageUrl(symbol: string, volume = true): string {
  return `/api/v1/market/kline/${symbol}/image?volume=${volume}`
}
