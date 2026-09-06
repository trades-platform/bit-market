import client from "./client"
import type { IndicatorConfig } from "../components/chart/types"

/** The preferences document's wire shape (validated server-side). */
export interface ChartPrefsDocument {
  version: number
  intervals: string[]
  config: IndicatorConfig
  gridCols: number
  gridInterval: string
}

/** GET response: the effective document plus whether one is stored —
 * `stored: false` (defaults served) is the client's one-time-adoption
 * signal. */
export interface ChartPrefsResponse extends ChartPrefsDocument {
  stored: boolean
}

export async function getChartPreferences(): Promise<ChartPrefsResponse> {
  const { data } = await client.get<ChartPrefsResponse>("/preferences/chart")
  return data
}

export async function putChartPreferences(
  doc: ChartPrefsDocument,
): Promise<ChartPrefsResponse> {
  const { data } = await client.put<ChartPrefsResponse>("/preferences/chart", doc)
  return data
}
