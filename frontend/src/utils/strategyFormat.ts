/** Display helpers shared by the 策略 tab components. */

import type { AlertStatus, RunStatus, StrategyPreset } from "../api/strategies"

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

/** Distinct, readable colours for per-code chart lines. */
export const CODE_COLORS = [
  "#2563eb", "#dc2626", "#16a34a", "#d97706", "#7c3aed", "#0891b2", "#db2777", "#4b5563",
  "#65a30d", "#ea580c", "#0d9488", "#9333ea",
]

export function codeColor(index: number): string {
  return CODE_COLORS[index % CODE_COLORS.length]
}
