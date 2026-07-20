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
  // Narrows a futures analysis to one category; ignored for non-futures scopes.
  futures_category?: "index" | "continuous" | "main"
  // Ad-hoc code list to analyse directly (e.g. sector boards), bypassing
  // group/type resolution. Names default to the code; the caller enriches.
  codes?: string[]
  // Routing domain for ``codes`` — the A-share 板块 domains, so board names
  // (e.g. 半导体) resolve via tdx instead of being skipped.
  market?: string
}

// The trend analysis is delivered by the screening framework's `trend_quadrant`
// screener. Its snapshot carries the two blended scores, the quadrant label, and
// the per-frequency MA angles; map them back into the four-quadrant shape above.
interface TrendQuadrantSnapshot {
  short: number
  long: number
  quadrant: number
  intraday: AnalysisFrequencyAngles
  daily: AnalysisFrequencyAngles
}

interface ScreenResult {
  code: string
  name: string
  score: number
  snapshot: TrendQuadrantSnapshot
}

interface ScreenRun {
  results: ScreenResult[]
  skipped: string[]
}

interface ScreenBatchItem {
  key?: string | null
  screener: string
  frequency: string
  run: ScreenRun | null
  error: string | null
}

interface ScreenBatchResponse {
  items: ScreenBatchItem[]
}

export async function runAnalysis(req: AnalysisRequest): Promise<AnalysisRun> {
  // Delivered by the `trend_quadrant` screener via the batch endpoint (a one-job
  // batch), so it shares the same server code path as every other screen.
  const { data } = await client.post<ScreenBatchResponse>("/screening/run-batch", {
    ...req,
    jobs: [{ screener: "trend_quadrant", frequency: "1d", params: {} }],
  })
  const item = data.items[0]
  if (!item || !item.run) {
    throw new Error(item?.error || "analysis failed")
  }
  return {
    results: item.run.results.map((r) => ({
      code: r.code,
      name: r.name,
      short_score: r.snapshot.short,
      long_score: r.snapshot.long,
      group: r.snapshot.quadrant,
      snapshot: { intraday: r.snapshot.intraday, daily: r.snapshot.daily },
    })),
    skipped: item.run.skipped,
  }
}
