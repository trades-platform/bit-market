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
  options?: ScreenerParamOption[] | null
}

export interface ScreenerDescriptor {
  name: string
  label: string
  description: string
  params: ScreenerParamSpec[]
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
  const { data } = await client.post<ScreenRun>("/screening/run", req)
  return data
}
