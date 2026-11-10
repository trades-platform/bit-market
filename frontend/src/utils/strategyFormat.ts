/** Display helpers shared by the 策略 tab components. */

import type { AlertStatus, RunStatus, Strategy, StrategyPreset } from "../api/strategies"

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
  if (s.pool_kind === "list") return `列表 ${s.pool_codes.length} 只`
  if (s.group_missing) return "分组已删除"
  return `分组 ${s.group_name ?? `#${s.group_id}`}${s.group_owned ? "" : "（非本人分组）"}`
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
  "#65a30d", "#ea580c", "#0d9488", "#9333ea",
]

export function codeColor(index: number): string {
  return CODE_COLORS[index % CODE_COLORS.length]
}
