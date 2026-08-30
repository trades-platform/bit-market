import client from "./client"

export interface RsBenchmarkItem {
  code: string
  name: string
  market: string
  enabled: boolean
  sort_order: number
}

export interface RsMappingItem {
  code: string
  name: string
  is_default: boolean
}

/** The benchmark-index catalogue for the chart's RS selector. */
export async function listRsBenchmarks(): Promise<RsBenchmarkItem[]> {
  const { data } = await client.get<RsBenchmarkItem[]>("/rs-benchmarks")
  return data
}

/** A stock's mapped benchmarks with the default flag; creates nothing. */
export async function getRsMapping(type: string, code: string): Promise<RsMappingItem[]> {
  const { data } = await client.get<RsMappingItem[]>(`/relative-strength/${type}/${code}`)
  return data
}

/** Persist the stock's default benchmark (survives restarts). */
export async function setDefaultBenchmark(
  type: string,
  code: string,
  benchmark: string,
): Promise<RsMappingItem> {
  const { data } = await client.put<RsMappingItem>(
    `/relative-strength/${type}/${code}/default`,
    { benchmark },
  )
  return data
}
