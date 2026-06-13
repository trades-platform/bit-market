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

/**
 * Render the candlestick PNG for a caller-supplied indicator config and return
 * a blob object URL. Goes through the axios client so the Bearer token is sent;
 * callers must revoke the URL with URL.revokeObjectURL when done.
 */
export async function klineImageObjectUrl(
  symbol: string,
  config: IndicatorConfig,
  interval = "1d",
  start = "-1y",
  market?: string,
): Promise<string> {
  const { data } = await client.post<Blob>(
    `/market/kline/${symbol}/image`,
    config,
    {
      params: { interval, start, ...(market ? { market } : {}) },
      responseType: "blob",
    },
  )
  return URL.createObjectURL(data)
}

export interface BatchImageItem {
  code: string
  market?: string
}

interface BatchImageResponse {
  images: { code: string; image: string | null }[]
}

/**
 * Render PNGs for many symbols in one request. Returns a map of code -> data URI
 * for symbols that produced an image (failures are omitted). Data URIs need no
 * cleanup (unlike blob object URLs), so the grid can drop them freely.
 */
export async function klineImagesBatch(
  items: BatchImageItem[],
  config: IndicatorConfig,
  interval = "1d",
  start = "-1y",
): Promise<Record<string, string>> {
  const { data } = await client.post<BatchImageResponse>(`/market/kline/images`, {
    symbols: items,
    config,
    interval,
    start,
  })
  const out: Record<string, string> = {}
  for (const it of data.images) {
    if (it.image) out[it.code] = `data:image/png;base64,${it.image}`
  }
  return out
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
