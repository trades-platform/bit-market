// Pure helpers for the trend brief (trend_insight): label tables shared with the alert feed, the
// routing-domain choices, error wording and the column→row reshaping of `brief.recent`.
// Kept free of Vue/axios so they can be unit-tested on their own.

/** Direction labels; the alert feed (AdminAlertView) and the email renderer use the same table. */
export const TREND_DIRECTION_LABELS: Record<string, string> = {
  up: "向上",
  down: "向下",
  short_up_long_down: "短上长下",
  short_down_long_up: "短下长上",
  unknown: "未知",
}
export const TREND_STRENGTH_LABELS: Record<string, string> = {
  strong: "偏强",
  normal: "中性",
  weak: "偏弱",
  unknown: "未知",
}
export const TREND_DIVERGENCE_LABELS: Record<string, string> = {
  bearish: "顶背离",
  bullish: "底背离",
  none: "无",
  unknown: "未知",
}
export const SUMMARY_SOURCE_LABELS: Record<string, string> = {
  agent: "agent 讨论",
  panel: "agent 讨论", // alerts stored before the rename

  llm: "API 模型",
  rules: "规则模板",
  rules_fallback: "规则模板(回退)",
}
export const SUMMARIZER_LABELS: Record<string, string> = {
  agent: "agent 讨论",
  llm: "API 模型",
  rules: "规则模板",
}
/** The form's "let the server decide" choice: the request then carries no summarizer at all. */
export const AUTO_SUMMARIZER = "auto"
export type FormSummarizer = "auto" | "rules" | "llm" | "agent"

/** The automatic choice's label, naming what the server currently resolves it to. */
export function autoSummarizerLabel(defaultSummarizer: unknown): string {
  const current = typeof defaultSummarizer === "string" ? labelOf(SUMMARIZER_LABELS, defaultSummarizer) : "规则模板"
  return `自动（当前默认：${current}）`
}

/** What a form choice will actually run: `auto` is the server's announced default (else rules). */
export function effectiveSummarizer(choice: string, defaultSummarizer: unknown): string {
  if (choice !== AUTO_SUMMARIZER) return choice
  return typeof defaultSummarizer === "string" && defaultSummarizer !== "" ? defaultSummarizer : "rules"
}

/** Why the agent did not run (`summary.fallback_detail` / meta `default_reason`): fixed codes. */
export const AGENT_REASON_LABELS: Record<string, string> = {
  not_configured: "未配置可用的 agent 预设",
  disabled: "agent 摘要未启用",
  no_permission: "无权限使用 agent",
  polyagent_missing: "polyagent 未安装",
  agent_busy: "agent 繁忙",
  agent_start_failed: "agent 启动失败",
  agent_timeout: "agent 超时",
  agent_budget: "agent 预算用尽",
}
/** Why an LLM/agent summary fell back to the rules text (`summary.fallback_reason`). */
export const FALLBACK_REASON_LABELS: Record<string, string> = {
  parse_error: "模型输出无法解析或超出长度限制",
  stance_mismatch: "模型结论与规则判定的方向不一致",
  unknown_number: "模型引用了简报中不存在的数字",
  unsupported_number: "模型使用了无法核对的数值/日期写法",
  provider_error: "API 模型调用失败",
  timeout: "超时",
  prompt_too_large: "简报超出讨论输入上限",
  discussion_failed: "讨论未能完成",
  cancelled: "讨论被取消",
  start_failed: "讨论成员启动失败",
  provider_mismatch: "讨论使用的模型配置与预设不一致",
  agent_unavailable: "agent 不可用，已改用规则模板",
  slot_timeout: "等待 agent 名额超时",
}
export const IDENTITY_LABELS: Record<string, string> = {
  verified: "身份已核验",
  unverified: "身份未核验",
}

/** The table's own entry for `key` (never an inherited one such as `constructor`/`__proto__`). */
export function lookup(table: Record<string, string>, key: string): string | undefined {
  return Object.hasOwn(table, key) ? table[key] : undefined
}

/** `table[value]`, or the value itself when the table does not know it (never hides a new value). */
export function labelOf(table: Record<string, string>, value: unknown): string {
  if (value === null || value === undefined || value === "") return "—"
  const key = String(value)
  return lookup(table, key) ?? key
}

export interface MarketOption {
  value: string
  label: string
}

/** `""` = automatic routing (own 自选 row / instrument type, else cn_stock). The rest mirror the
 *  backend's accepted `market` set (`app/api/trend_insight.py: MARKETS`), which /meta does not list. */
export const TREND_MARKET_OPTIONS: readonly MarketOption[] = [
  { value: "", label: "自动" },
  { value: "cn_stock", label: "A股 (cn_stock)" },
  { value: "cn_etf", label: "ETF (cn_etf)" },
  { value: "cn_index", label: "指数 (cn_index)" },
  { value: "cn_industry", label: "板块·行业 (cn_industry)" },
  { value: "cn_concept", label: "板块·概念 (cn_concept)" },
  { value: "cn_strategy", label: "板块·策略 (cn_strategy)" },
  { value: "cn_sw_l1", label: "板块·申万一级 (cn_sw_l1)" },
  { value: "cn_sw_l2", label: "板块·申万二级 (cn_sw_l2)" },
  { value: "cn_sw_l3", label: "板块·申万三级 (cn_sw_l3)" },
  { value: "cn_future", label: "期货合约 (cn_future)" },
  { value: "cn_future_main", label: "期货主力 (cn_future_main)" },
  { value: "cn_future_continuous", label: "期货主连 (cn_future_continuous)" },
  { value: "cn_future_index", label: "期货指数 (cn_future_index)" },
]

export function marketLabel(value: string | null | undefined): string {
  if (!value) return "—"
  return TREND_MARKET_OPTIONS.find((o) => o.value === value)?.label ?? value
}

const INDICATOR_NAMES: Record<string, string> = { slope: "斜率", eff: "效率", rsrs: "RSRS" }

/** `slope20` → `20根斜率`; an unknown key is shown as is. */
export function indicatorLabel(key: string): string {
  const m = /^([a-z]+)(\d+)$/.exec(key)
  const name = m ? lookup(INDICATOR_NAMES, m[1]) : undefined
  return m && name ? `${m[2]}根${name}` : key
}

const RECENT_FIELD_NAMES: Record<string, string> = {
  value: "值",
  pct: "分位",
  chg: "变化",
  streak: "同号根数",
}

/** A `brief.recent` column header: `date` → 日期, `close` → 收盘, `slope20.pct` → `20根斜率 分位`.
 *  Only a known `<key>.<field>` pair is translated; anything else is shown in full. */
export function recentColumnLabel(column: string): string {
  if (column === "date") return "日期"
  if (column === "close") return "收盘"
  const dot = column.indexOf(".")
  if (dot < 0) return indicatorLabel(column)
  const key = column.slice(0, dot)
  const field = lookup(RECENT_FIELD_NAMES, column.slice(dot + 1))
  const indicator = indicatorLabel(key)
  return field && indicator !== key ? `${indicator} ${field}` : column
}

/** A value for a table cell: `—` when missing, integers as is, others to 6 significant digits
 *  (the brief already rounds closes to 5 and indicators to 3; this only trims float noise). */
export function formatCell(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—"
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return "—"
    if (Number.isInteger(value)) return String(value)
    return Number(value.toPrecision(6)).toString()
  }
  if (typeof value === "boolean") return value ? "是" : "否"
  return String(value)
}

export interface RecentTable {
  columns: string[]
  rows: unknown[][]
}

/**
 * `brief.recent` arrives column-wise (`{date: [...], close: [...], "slope20.value": [...]}`).
 * Rows, newest first; a column shorter than `date` reads as missing (`null`) rather than shifting.
 */
export function recentRows(recent: Record<string, unknown[]> | null | undefined): RecentTable {
  if (!recent) return { columns: [], rows: [] }
  const columns = Object.keys(recent)
  const ordered = [
    ...columns.filter((c) => c === "date"),
    ...columns.filter((c) => c === "close"),
    ...columns.filter((c) => c !== "date" && c !== "close"),
  ]
  const length = Math.max(0, ...ordered.map((c) => (Array.isArray(recent[c]) ? recent[c].length : 0)))
  const rows: unknown[][] = []
  for (let i = length - 1; i >= 0; i -= 1) {
    rows.push(ordered.map((c) => {
      const col = Array.isArray(recent[c]) ? recent[c] : []
      const offset = length - col.length // align columns at their newest end
      return i - offset >= 0 ? col[i - offset] ?? null : null
    }))
  }
  return { columns: ordered, rows }
}

/** Wait used when a `Retry-After` header is present but unreadable. */
export const RETRY_AFTER_DEFAULT_S = 5
/** Upper bound on any wait, so a hostile or broken header cannot lock the form. */
export const RETRY_AFTER_MAX_S = 120
// RFC 9110 IMF-fixdate, e.g. "Sun, 06 Nov 1994 08:49:37 GMT".
const HTTP_DATE = /^[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT$/

/**
 * `Retry-After` as whole seconds in [0, RETRY_AFTER_MAX_S]: non-negative integer seconds or an
 * IMF-fixdate. Absent → null; present but malformed (`-5`, `1.5`, junk) → the default.
 */
export function parseRetryAfter(header: unknown, now: number = Date.now()): number | null {
  if (header === null || header === undefined) return null
  const text = String(header).trim()
  if (!text) return null
  let seconds: number
  if (/^\d+$/.test(text)) {
    seconds = Number(text)
  } else if (HTTP_DATE.test(text) && Number.isFinite(Date.parse(text))) {
    seconds = Math.ceil((Date.parse(text) - now) / 1000)
  } else {
    return RETRY_AFTER_DEFAULT_S
  }
  if (!Number.isFinite(seconds)) return RETRY_AFTER_MAX_S
  return Math.min(RETRY_AFTER_MAX_S, Math.max(0, seconds))
}

/** Which summarizers a 503 blocks: the fetch gate (or an unmarked 503) blocks every request, the
 *  LLM / agent gate only requests using that summarizer. */
export type RetryScope = "all" | "llm" | "agent"

/** The backend names the busy gate (`busy (fetch|llm|agent)`); an agent that cannot run at all
 *  (`(start_failed)` etc.) only concerns agent requests. */
export function retryScope(detail: unknown, requestSummarizer: string): RetryScope {
  const text = detailText(detail)
  if (/\(fetch\)/.test(text)) return "all"
  if (/\(llm\)/.test(text)) return "llm"
  if (/\((agent|panel)\)/.test(text)) return "agent"
  return requestSummarizer === "agent" ? "agent" : "all"
}

/** Whether a pending retry window of `scope` blocks a request with `summarizer`. */
export function retryBlocks(scope: RetryScope, summarizer: string): boolean {
  return scope === "all" || scope === summarizer
}

/** Seconds left until an absolute deadline (ms), recomputed from the clock so a sleeping tab
 *  never waits longer than asked. */
export function remainingSeconds(untilMs: number, now: number = Date.now()): number {
  return Math.max(0, Math.ceil((untilMs - now) / 1000))
}

/** Path segments the backend serves itself under /trend-insight/ (a code spelled like one would
 *  hit that route instead of the report). Compared case-insensitively. */
export const RESERVED_TREND_CODES: readonly string[] = ["meta", "agents"]

export function isReservedTrendCode(code: string): boolean {
  return RESERVED_TREND_CODES.includes(code.trim().toLowerCase())
}

/** Shape check of a `/trend-insight/{code}` success body (protocol fields only). */
export function isTrendReportBody(data: unknown): boolean {
  if (!data || typeof data !== "object" || Array.isArray(data)) return false
  const d = data as Record<string, unknown>
  const objOrNull = (v: unknown) => v === null || (typeof v === "object" && !Array.isArray(v))
  return (
    typeof d.code === "string" &&
    typeof d.status === "string" &&
    typeof d.market === "string" &&
    typeof d.identity === "string" &&
    typeof d.bars_used === "number" &&
    objOrNull(d.brief) &&
    objOrNull(d.summary)
  )
}

/** Shape check of a `/trend-insight/meta` body. */
export function isTrendMetaBody(data: unknown): boolean {
  if (!data || typeof data !== "object") return false
  const d = data as Record<string, unknown>
  return ["profiles", "providers", "summarizers", "agents"].every((k) => Array.isArray(d[k]))
}

export interface TrendErrorInfo {
  message: string
  /** Seconds to wait before retrying (503 only). */
  retryAfter: number | null
}

/** The server's `detail`: a string, or FastAPI's validation list (`[{loc, msg}]`). */
function detailText(detail: unknown): string {
  if (typeof detail === "string") return detail
  if (Array.isArray(detail)) {
    return detail
      .map((d) => {
        if (!d || typeof d !== "object") return ""
        const { loc, msg } = d as { loc?: unknown; msg?: unknown }
        const field = Array.isArray(loc) ? loc[loc.length - 1] : ""
        return typeof msg === "string" ? (field ? `${String(field)}: ${msg}` : msg) : ""
      })
      .filter(Boolean)
      .join("；")
  }
  return ""
}

/** Readable wording for a failed `/trend-insight/{code}` call; the server's `detail` is appended. */
export function describeTrendError(
  status: number | null,
  detail: unknown,
  retryAfterHeader?: unknown,
): TrendErrorInfo {
  const text = detailText(detail)
  const extra = text ? `（${text}）` : ""
  const retryAfter = status === 503 ? parseRetryAfter(retryAfterHeader) : null
  switch (status) {
    case null:
      return { message: "网络错误，未能连接到服务器", retryAfter: null }
    case 403:
      return { message: `无权限：该 agent 预设仅限 agent 管理员使用${extra}`, retryAfter: null }
    case 404:
      return { message: `没有该标的的行情数据，请检查代码或市场${extra}`, retryAfter: null }
    case 422:
      return { message: `参数无效${extra}`, retryAfter: null }
    case 502:
      return { message: `行情数据或趋势分析失败${extra}`, retryAfter: null }
    case 503:
      return {
        message: `服务繁忙或暂不可用，请稍后重试${retryAfter ? `（约 ${retryAfter} 秒后）` : ""}${extra}`,
        retryAfter,
      }
    case 504:
      return { message: `分析超时，请稍后重试${extra}`, retryAfter: null }
    default:
      return { message: `请求失败 (HTTP ${status})${extra}`, retryAfter: null }
  }
}

/** `mm:ss` for an elapsed or remaining number of seconds. */
export function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds))
  return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`
}
