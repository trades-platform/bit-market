import client from "./client"
import type { ChartPayload, IndicatorConfig, RangeStats } from "../components/chart/types"

interface IndicatorResponse {
  indicators: Record<string, (number | null)[]>
  indicator_map: Record<string, string[]>
  indicator_styles: Record<string, { color: string; width: number }>
  sub_panels: string[]
}

export async function getKline(symbol: string, market?: string): Promise<ChartPayload> {
  const { data } = await client.get<ChartPayload>(`/market/kline/${symbol}`, {
    params: market ? { market } : undefined,
  })
  return data
}

export async function getKlinePayload(
  symbol: string,
  config: IndicatorConfig,
  interval = "1d",
  start = "-1y",
  market?: string,
): Promise<ChartPayload> {
  const { data } = await client.post<ChartPayload>(
    `/market/kline/${symbol}/payload`,
    config,
    { params: { interval, start, ...(market ? { market } : {}) } },
  )
  return data
}

export async function getKlineIndicators(
  symbol: string,
  config: IndicatorConfig,
  interval = "1d",
  start = "-1y",
  market?: string,
): Promise<IndicatorResponse> {
  const { data } = await client.post<IndicatorResponse>(
    `/market/kline/${symbol}/indicators`,
    config,
    { params: { interval, start, ...(market ? { market } : {}) } },
  )
  return data
}

export async function analyzeKlineRange(
  symbol: string,
  range: { start: string | null; end: string | null },
  market?: string,
): Promise<RangeStats> {
  const { data } = await client.post<RangeStats>(
    `/market/kline/${symbol}/analysis`,
    range,
    { params: market ? { market } : undefined },
  )
  return data
}

/** URL for the static PNG endpoint (includes auth via the shared client baseURL). */
export function klineImageUrl(symbol: string, volume = true, market?: string): string {
  const q = new URLSearchParams({ volume: String(volume) })
  if (market) q.set("market", market)
  return `/api/v1/market/kline/${symbol}/image?${q.toString()}`
}
