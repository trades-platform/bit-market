import client from "./client"

export interface AnalysisFrequencyAngles {
  ma20: number
  ma60: number
}

export interface AnalysisSnapshot {
  intraday: AnalysisFrequencyAngles
  daily: AnalysisFrequencyAngles
}

export interface AnalysisResult {
  code: string
  name: string
  short_score: number
  long_score: number
  // Quadrant 1-4 from the signs of the two scores.
  group: number
  snapshot: AnalysisSnapshot
}

export interface AnalysisRun {
  results: AnalysisResult[]
  skipped: string[]
}

export interface AnalysisRequest {
  group_ids: number[]
  // When set, analyse every instrument of this type (including ungrouped ones).
  instrument_type?: string
}

export async function runAnalysis(req: AnalysisRequest): Promise<AnalysisRun> {
  const { data } = await client.post<AnalysisRun>("/analysis/run", req)
  return data
}
