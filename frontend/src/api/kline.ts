import client from "./client"
import type { ChartPayload, IndicatorConfig } from "../components/chart/types"

interface IndicatorResponse {
  indicators: Record<string, (number | null)[]>
  indicator_map: Record<string, string[]>
  indicator_styles: Record<string, { color: string; width: number }>
  sub_panels: string[]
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
    {
      // Futures (nanhua) K-lines can take 10-20s: every request multiplexes
      // over one WebSocket and is serialized behind the backend's nanhua gate,
      // so a multi-interval chart's slowest interval blows past the client's
      // 10s default and gets aborted mid-flight ("加载失败"). Allow well beyond
      // that so the browser waits for the 200 the backend actually returns.
      timeout: 60000,
      params: { interval, start, ...(market ? { market } : {}) },
    },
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
    {
      // Same slow-futures rationale as getKlinePayload above.
      timeout: 60000,
      params: { interval, start, ...(market ? { market } : {}) },
    },
  )
  return data
}

/** URL for the static PNG endpoint (includes auth via the shared client baseURL). */
export function klineImageUrl(symbol: string, volume = true, market?: string): string {
  const q = new URLSearchParams({ volume: String(volume) })
  if (market) q.set("market", market)
  return `/api/v1/market/kline/${symbol}/image?${q.toString()}`
}

export interface BatchImageItem {
  code: string
  market?: string
}

interface BatchPayloadResponse {
  payloads: { code: string; payload: ChartPayload | null }[]
}

/**
 * Fetch engine-neutral chart payloads for many symbols in one request, so the
 * image wall can render each cell client-side with lightweight-charts instead of
 * pulling server-rendered PNGs. One batched backend call per chunk; symbols that
 * fail are omitted from the returned map.
 */
export async function klinePayloadsBatch(
  items: BatchImageItem[],
  config: IndicatorConfig,
  interval = "1d",
  start = "-1y",
): Promise<Record<string, ChartPayload>> {
  const { data } = await client.post<BatchPayloadResponse>(`/market/kline/payloads`, {
    symbols: items,
    config,
    interval,
    start,
  })
  const out: Record<string, ChartPayload> = {}
  for (const it of data.payloads) {
    if (it.payload) out[it.code] = it.payload
  }
  return out
}
