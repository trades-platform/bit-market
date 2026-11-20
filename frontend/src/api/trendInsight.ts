import { AxiosError, isCancel } from "axios"
import client from "./client"
import type { InstrumentType } from "./instruments"
import {
  type RetryScope,
  describeTrendError,
  isTrendMetaBody,
  RESERVED_TREND_CODES,
  isTrendReportBody,
  retryScope,
} from "../utils/trendInsight"

// GET /api/v1/trend-insight/meta and /trend-insight/{code} (app/api/trend_insight.py).

export interface TrendProfileOption {
  name: string
  label: string
  freq: string
}

export interface TrendProviderOption {
  id: number
  name: string
  enabled: boolean
}

export interface TrendAgentOption {
  id: string
  label: string
  enabled: boolean
  /** Needs an agent admin (`trend_agent_admins`); multi-member presets are restricted by default. */
  restricted?: boolean
  members?: number
}

export type TrendSummarizer = "rules" | "llm" | "agent"

/** Agent choices (`agent` in `summarizers`, `agents`) only list the presets the caller may use. */
export interface TrendMeta {
  profiles: TrendProfileOption[]
  providers: TrendProviderOption[]
  summarizers: string[]
  agents: TrendAgentOption[]
  /** What an unspecified summarizer resolves to for this caller: `agent` when a usable preset exists, else `rules`. */
  default_summarizer?: TrendSummarizer | string
  default_agent_id?: string | null
  /** Why the default is not `agent` (a fixed reason code; null when it is). */
  default_reason?: string | null
  /** The same in Chinese. */
  default_note?: string | null
}

export type TrendDirection = "up" | "down" | "short_up_long_down" | "short_down_long_up" | "unknown"
export type TrendStrength = "strong" | "normal" | "weak" | "unknown"
export type TrendDivergence = "bearish" | "bullish" | "none" | "unknown"
export type TrendIdentity = "verified" | "unverified"

export interface TrendLabels {
  direction: TrendDirection | string
  /** The previous bar had a known direction different from this one (false when not comparable). */
  direction_changed: boolean
  short_flipped: boolean
  confirm: Record<string, number>
  regime_bars: number | null
  divergence: TrendDivergence | string
  strength: TrendStrength | string
  reasons: string[]
}

export interface TrendIndicatorLatest {
  /** `"inf"`/`"-inf"` when an extreme slope overflows (the brief keeps JSON finite). */
  value: number | "inf" | "-inf" | null
  pct: number | null
  pct_n: number | null
  chg: number | null
  streak: number | null
}

export interface TrendSubject {
  code: string
  name: string
  market: string
  identity: TrendIdentity | string
  identity_note: string
}

export interface TrendBriefJson {
  as_of: string
  profile: string
  labels: TrendLabels
  /** Absent with `detail=labels`. */
  latest?: Record<string, TrendIndicatorLatest>
  coverage?: Record<string, string>
  /** Column-wise (`date`, `close`, `<key>.<field>`); absent when `recent=0`. */
  recent?: Record<string, unknown[]>
  pct?: Record<string, number | null>
  subject?: TrendSubject
}

export interface TrendSummary {
  headline: string
  text: string
  source: "rules" | "llm" | "agent" | "rules_fallback" | string
  model: string | null
  fallback_reason: string | null
  /** Why the agent was not used (`fallback_reason === "agent_unavailable"`). */
  fallback_detail?: string | null
  dissent: string | null
}

export interface TrendReportResponse {
  code: string
  name: string
  status: "ok" | "insufficient" | "error" | "no_data" | string
  error: string | null
  bars_used: number
  brief: TrendBriefJson | null
  summary: TrendSummary | null
  market: string
  identity: TrendIdentity | string
  identity_note: string
}

export interface TrendReportQuery {
  profile?: string
  summarizer?: TrendSummarizer
  provider_id?: number
  agent_id?: string
  recent?: number
  /** Which of the caller's own 自选 rows to read (when one code exists under several types). */
  type?: InstrumentType
  /** Explicit routing domain; omit for automatic routing. */
  market?: string
}

/** A failed trend request with readable wording; `retryAfter` (seconds) and the summarizers it
 *  blocks (`retryScope`) are set on 503. */
export class TrendRequestError extends Error {
  readonly status: number | null
  readonly retryAfter: number | null
  readonly retryScope: RetryScope
  readonly cancelled: boolean

  constructor(
    message: string,
    status: number | null,
    retryAfter: number | null,
    { cancelled = false, scope = "all" as RetryScope } = {},
  ) {
    super(message)
    this.name = "TrendRequestError"
    this.status = status
    this.retryAfter = retryAfter
    this.retryScope = scope
    this.cancelled = cancelled
  }
}

class ProtocolError extends Error {}

function toTrendError(err: unknown, summarizer = "rules"): TrendRequestError {
  if (err instanceof TrendRequestError) return err
  if (isCancel(err) || (err instanceof AxiosError && err.code === AxiosError.ERR_CANCELED)) {
    return new TrendRequestError("已取消", null, null, { cancelled: true })
  }
  if (err instanceof ProtocolError) return new TrendRequestError(err.message, 200, null)
  if (err instanceof AxiosError) {
    if (err.code === AxiosError.ECONNABORTED || err.code === AxiosError.ETIMEDOUT) {
      return new TrendRequestError("等待超时，请稍后重试", null, null)
    }
    const status = err.response?.status ?? null
    const detail = err.response?.data?.detail
    const info = describeTrendError(status, detail, err.response?.headers?.["retry-after"])
    const scope = status === 503 ? retryScope(detail, summarizer) : "all"
    return new TrendRequestError(info.message, status, info.retryAfter, { scope })
  }
  return new TrendRequestError(err instanceof Error ? err.message : "请求失败", null, null)
}

export async function getTrendMeta(): Promise<TrendMeta> {
  try {
    const { data } = await client.get<TrendMeta>("/trend-insight/meta")
    if (!isTrendMetaBody(data)) throw new ProtocolError("协议错误：服务器返回的不是趋势小结选项")
    return data
  } catch (err) {
    throw toTrendError(err)
  }
}

/**
 * One instrument's trend report. The server bounds rules/LLM requests at 45 s; an agent request
 * runs much longer, so it has no client-side timeout (cancel it with `signal`). Cancelling only
 * stops waiting: work already admitted on the server finishes on its own budget.
 */
export async function getTrendReport(
  code: string,
  query: TrendReportQuery = {},
  signal?: AbortSignal,
  /** What the request will run when `query.summarizer` is omitted (meta's `default_summarizer`):
   *  sets the client timeout and which summarizer a 503 blocks. */
  expected?: string,
): Promise<TrendReportResponse> {
  const runs = query.summarizer ?? expected ?? "rules"
  if (RESERVED_TREND_CODES.includes(code)) {
    // Would be routed to the backend's own /trend-insight/<segment> (matched case-sensitively).
    throw new TrendRequestError(`代码「${code}」与保留路径冲突，无法直接查询`, null, null)
  }
  const params: Record<string, string | number> = {}
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== null && value !== "") params[key] = value as string | number
  }
  try {
    const { data } = await client.get<TrendReportResponse>(`/trend-insight/${encodeURIComponent(code)}`, {
      params,
      signal,
      timeout: runs === "agent" ? 0 : 60_000,
    })
    if (!isTrendReportBody(data)) throw new ProtocolError("协议错误：服务器返回的不是趋势报告")
    return data
  } catch (err) {
    throw toTrendError(err, runs)
  }
}
