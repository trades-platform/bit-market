/** Display helpers shared by the 策略 tab components. */

import type { AlertStatus, RunStatus, Strategy, StrategyPreset, StrategyReturns } from "../api/strategies"

export function fmtNum(value: number | null | undefined, digits = 4): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—"
  return value.toFixed(digits)
}

export function fmtMoney(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—"
  return value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

/** A 0..1 weight as a percentage. */
export function fmtWeight(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—"
  return `${(value * 100).toFixed(digits)}%`
}

/** An already-percent value (payload `*_pct`). */
export function fmtPct(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—"
  return `${value}%`
}

/** Share counts: integers as is; fractional adjusted units (after a 前复权 rescale) to 2 decimals. */
export function fmtShares(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—"
  return Number.isInteger(value)
    ? value.toLocaleString()
    : value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

/** A 0..1 return as a signed percentage (`+1.25%` / `-0.83%` / `0.00%`). */
export function fmtReturn(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—"
  return `${value > 0 ? "+" : ""}${(value * 100).toFixed(2)}%`
}

/** A-share colours: red up, green down. */
export function returnClass(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "text-gray-400"
  if (value > 0) return "text-red-600"
  if (value < 0) return "text-green-600"
  return "text-gray-700"
}

/** Which day `day` is: 今日, MM-DD within the current year, else the full date; "" when none. */
export function returnDayHint(r: StrategyReturns): string {
  if (!r.day_as_of) return ""
  if (r.day_is_today) return "今日"
  return r.day_as_of.slice(0, 4) === r.month_period.slice(0, 4) ? r.day_as_of.slice(5) : r.day_as_of
}

export const RUN_STATUS_LABELS: Record<RunStatus, string> = { ok: "成功", skipped: "跳过", error: "失败" }

export const ALERT_STATUS_LABELS: Record<AlertStatus, string> = {
  not_requested: "未发送",
  dispatching: "发送中",
  sent: "已送达",
  partial: "部分送达",
  failed: "发送失败",
}

export const TRIGGER_LABELS: Record<string, string> = { schedule: "定时", manual: "手动" }

export const VERDICT_LABELS: Record<string, string> = {
  pass: "通过",
  below_minimum: "低于下限",
  above_maximum: "高于上限",
  unavailable: "数据不足",
}

export const OUTCOME_LABELS: Record<string, string> = { invested: "持仓", cash: "空仓" }

export function signalTimeLabel(signalTime: string): string {
  return signalTime === "close" ? "收盘" : `盘中 ${signalTime}`
}

export function presetLabel(presets: readonly StrategyPreset[] | undefined, key: string): string {
  return presets?.find((p) => p.key === key)?.label ?? key
}

export function poolText(s: Strategy, presets: readonly StrategyPreset[]): string {
  if (s.pool_kind === "preset") return `预设池 ${presets.find((p) => p.key === s.preset)?.pool.length ?? "?"} 只`
  if (s.pool_missing) return "标的池已删除"
  return `标的池 ${s.pool_name ?? `#${s.pool_id}`} · ${s.pool_size ?? "?"} 只`
}

export function lastRunText(s: Strategy): string {
  const run = s.last_run
  if (!run) return "未运行"
  const parts = [RUN_STATUS_LABELS[run.status] ?? run.status]
  if (run.as_of) parts.push(run.as_of)
  if (run.nav !== null) parts.push(`净值 ${fmtNum(run.nav)}`)
  return parts.join(" · ")
}

export function lastRunClass(s: Strategy): string {
  const status = s.last_run?.status
  if (status === "error") return "text-red-600"
  if (status === "skipped") return "text-amber-600"
  return "text-gray-600"
}

/** Distinct, readable colours for per-code chart lines. */
export const CODE_COLORS = [
  "#2563eb", "#dc2626", "#16a34a", "#d97706", "#7c3aed", "#0891b2", "#db2777", "#4b5563",
  "#65a30d", "#ea580c", "#0d9488", "#9333ea", "#0284c7", "#c026d3", "#a16207", "#be123c",
  "#1e3a8a", "#164e63",
]

/** Seeds the hash so the presets' ETFs (and 510300/510500/159949) all get different colours. */
const CODE_COLOR_SEED = 3786

/** A code's palette slot from the code alone (FNV-1a + murmur3 finaliser). */
function codeSlot(code: string): number {
  let h = (0x811c9dc5 ^ CODE_COLOR_SEED) >>> 0
  for (let i = 0; i < code.length; i++) h = Math.imul(h ^ code.charCodeAt(i), 0x01000193)
  h ^= h >>> 16
  h = Math.imul(h, 0x85ebca6b)
  h ^= h >>> 13
  h = Math.imul(h, 0xc2b2ae35)
  h ^= h >>> 16
  return (h >>> 0) % CODE_COLORS.length
}

/**
 * Colours for the codes of one chart: each code keeps its own colour in every strategy; only a
 * code whose colour is already taken in this chart moves to the next free one (codes taken in
 * code order, so the same set always gets the same colours).
 */
export function codeColors(codes: readonly string[]): Map<string, string> {
  const used = new Set<number>()
  const out = new Map<string, string>()
  for (const code of [...codes].sort()) {
    let slot = codeSlot(code)
    for (let i = 0; i < CODE_COLORS.length && used.has(slot); i++) slot = (slot + 1) % CODE_COLORS.length
    used.add(slot)
    out.set(code, CODE_COLORS[slot])
  }
  return out
}
