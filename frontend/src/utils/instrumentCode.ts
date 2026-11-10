import type { InstrumentType } from "../api/instruments"

/** Short Chinese label per instrument type, as shown next to codes. */
export const INSTRUMENT_TYPE_LABELS: Record<InstrumentType, string> = {
  etf: "ETF",
  cn_stock: "A股",
  hk_stock: "港股",
  us_stock: "美股",
  futures: "期货",
  sector: "板块",
}

/** The canonical (quote/store) form: 港股 zero-padded to 5 digits, 美股 upper-cased. */
export function normalizeCode(type: InstrumentType, code: string): string {
  const value = code.trim()
  if (type === "hk_stock" && /^\d+$/.test(value) && value.length < 5) {
    return value.padStart(5, "0")
  }
  if (type === "us_stock") {
    return value.toUpperCase()
  }
  return value
}

/** The `/market/quote` domain that resolves a type's names, or null when none does. */
export function quoteDomainOf(type: InstrumentType): string | null {
  if (type === "etf") return "cn_etf"
  if (type === "cn_stock") return "cn_stock"
  if (type === "hk_stock") return "hk_stock"
  if (type === "us_stock") return "us_stock"
  return null
}

/**
 * The canonical code when `raw` is complete enough to resolve as `type`, else null. A 股/ETF need
 * exactly 6 digits; 港股 accepts 1-5 digits (zero-padded to 5); 美股 is an alphabetic ticker.
 */
export function resolvableCode(type: InstrumentType, raw: string): string | null {
  const value = raw.trim()
  if (type === "hk_stock") {
    return /^\d{1,5}$/.test(value) ? normalizeCode(type, value) : null
  }
  if (type === "us_stock") {
    return /^[A-Za-z.]+$/.test(value) ? normalizeCode(type, value) : null
  }
  return /^\d{6}$/.test(value) ? value : null
}

/** What a well-formed code of `type` looks like, for validation hints; null when anything goes. */
export function codeFormatHint(type: InstrumentType): string | null {
  if (type === "etf" || type === "cn_stock") return "6 位数字"
  if (type === "hk_stock") return "1–5 位数字"
  if (type === "us_stock") return "英文字母代码"
  return null
}

/**
 * A best guess at a code's type from its shape alone: letters → 美股, 5 digits → 港股, 6 digits →
 * ETF/LOF when it starts with 1 or 5 (the SZ 15/16 and SH 5x fund ranges), else A股. Null when the
 * shape says nothing.
 */
export function inferInstrumentType(raw: string): InstrumentType | null {
  const value = raw.trim()
  if (/^[A-Za-z][A-Za-z.]*$/.test(value)) return "us_stock"
  if (/^\d{5}$/.test(value)) return "hk_stock"
  if (/^\d{6}$/.test(value)) return /^[15]/.test(value) ? "etf" : "cn_stock"
  return null
}
