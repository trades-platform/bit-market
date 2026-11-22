import client from "./client"

export interface ScreenResult {
  code: string
  name: string
  score: number
  snapshot: Record<string, unknown>
}

export interface ScreenRun {
  screener: string
  frequency: string
  results: ScreenResult[]
  skipped: string[]
  evaluated: number
}

export interface ScreenRequest {
  group_ids: number[]
  screener: string
  frequency: string
  params: Record<string, unknown>
  // When set, screen every instrument of this type (including ungrouped ones).
  instrument_type?: string
  // Narrows a futures screen to one category; ignored for non-futures scopes.
  futures_category?: "index" | "continuous" | "main"
  // Ad-hoc code list to screen directly (e.g. ETF constituents); bypasses
  // group/type scope. Names default to the code; the caller enriches.
  codes?: string[]
  // Routing domain for ``codes`` — the A-share 板块 domains (cn_industry …
  // cn_sw_l3), so board names (e.g. 半导体) resolve via tdx instead of skipped.
  market?: string
}

export interface FrequencyOption {
  value: string
  label: string
}

export interface ScreenerParamOption {
  value: string | number
  label: string
}

export interface ScreenerParamSpec {
  name: string
  label: string
  type: "int" | "float" | "string" | "enum"
  default: unknown
  min?: number | null
  max?: number | null
  help?: string | null
  placeholder?: string | null
  options?: ScreenerParamOption[] | null
}

export interface ScreenerDescriptor {
  name: string
  label: string
  description: string
  params: ScreenerParamSpec[]
  // Allowed request frequencies for a single-frequency screener; empty means
  // every catalog frequency is accepted.
  supported_frequencies: string[]
  // Fixed frequencies a multi-frequency screener evaluates together; empty for
  // single-frequency screeners. When non-empty the UI locks the period freq.
  frequencies: string[]
}

export interface ScreenerCatalog {
  screeners: ScreenerDescriptor[]
  frequencies: FrequencyOption[]
}

export async function getScreeners(): Promise<ScreenerCatalog> {
  const { data } = await client.get<ScreenerCatalog>("/screening/screeners")
  return data
}

export async function runScreen(req: ScreenRequest): Promise<ScreenRun> {
  // Route single-screener runs through the batch endpoint too, so every
  // screening call shares one server code path (one scope resolution + one
  // fetch per frequency). A one-job batch returns exactly one item.
  const { screener, frequency, params, ...scope } = req
  const { items } = await runScreenBatch({
    ...scope,
    jobs: [{ screener, frequency, params }],
  })
  const item = items[0]
  if (!item || !item.run) {
    throw new Error(item?.error || "screen failed")
  }
  return item.run
}

export interface ScreenJob {
  screener: string
  frequency: string
  params: Record<string, unknown>
  // Opaque correlation id echoed back on the matching result item.
  key?: string
}

export interface ScreenBatchRequest {
  group_ids: number[]
  instrument_type?: string
  futures_category?: "index" | "continuous" | "main"
  codes?: string[]
  // Routing domain for codes — 板块 domains route to the tdx backend. Optional;
  // omitted on stock/ETF screens (they resolve through the default chain).
  market?: string
  jobs: ScreenJob[]
}

export interface ScreenBatchItem {
  key?: string | null
  screener: string
  frequency: string
  run: ScreenRun | null
  error: string | null
}

export interface ScreenBatchResponse {
  items: ScreenBatchItem[]
}

export async function runScreenBatch(req: ScreenBatchRequest): Promise<ScreenBatchResponse> {
  // One scope resolution + one fetch per frequency server-side; a batch over a
  // large universe (esp. a cold cache) can take well past the default 10s, so
  // raise the timeout for this call only.
  const { data } = await client.post<ScreenBatchResponse>("/screening/run-batch", req, {
    timeout: 120000,
  })
  return data
}
