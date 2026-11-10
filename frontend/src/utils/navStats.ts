/**
 * Return and drawdown statistics of a strategy's NAV series (the 净值曲线 tab), computed in the
 * browser from the stored history (`ReplayView.dates` / `nav`, aligned by index).
 *
 * `nav` is portfolio value / initial capital, so the implied NAV before the first stored day is 1.0.
 * When the series starts at the strategy's first day, pass `base = 1` and the first period (and the
 * total) is measured from the initial capital, the first day's fees included. A window cut from a
 * longer history has no previous close: pass `base = null` and the first period starts at its own
 * first bar (a lone first bar then has no return and makes no period).
 *
 * Points whose NAV is missing, non-finite or not positive are skipped. A synthesized last day (a
 * cutoff-mode day committed at the cutoff) is a stored day like any other and is counted.
 */

/** Bars per year, the project's annualisation base (the momentum scorers' `annual: 250`). */
export const TRADING_DAYS_PER_YEAR = 250

export interface NavPoint {
  date: string
  nav: number
}

export type Granularity = "day" | "month" | "year"

export interface PeriodStat {
  /** `YYYY-MM-DD`, `YYYY-MM` or `YYYY`. */
  period: string
  startDate: string
  endDate: string
  /** The previous period's closing NAV (the base for the first one). */
  startNav: number
  endNav: number
  /** endNav / startNav - 1. */
  return: number
  /** Deepest fall within the period from its running high, the opening level included (0..1). */
  maxDrawdown: number
  bars: number
  trades: number
}

export interface DrawdownStat {
  /** Fall from the peak to the trough as a fraction (0..1); 0 when the NAV never fell below a high. */
  depth: number
  peak: NavPoint
  trough: NavPoint
  /** The first day back at or above the peak's NAV, null when not recovered by the series' end. */
  recovery: NavPoint | null
  /** Trading days (bars) from the peak to the trough. */
  declineBars: number
  /** Trading days from the peak to the recovery, or to the last bar when not recovered. */
  durationBars: number
}

export interface CurrentDrawdown {
  depth: number
  peak: NavPoint
}

export interface ReturnSummary {
  startNav: number
  endNav: number
  totalReturn: number
  /** Daily returns covered: every bar after the base (all bars with a base, one fewer without). */
  bars: number
  /** Compounded to TRADING_DAYS_PER_YEAR bars; null without any daily return. */
  annualized: number | null
  periods: number
  wins: number
  /** Share of periods with a positive return; null without periods. */
  winRate: number | null
  best: PeriodStat | null
  worst: PeriodStat | null
}

function isValidNav(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value > 0
}

/** The usable points of an index-aligned date/NAV pair of arrays. */
export function navPoints(dates: readonly string[], nav: readonly (number | null | undefined)[]): NavPoint[] {
  const points: NavPoint[] = []
  const n = Math.min(dates.length, nav.length)
  for (let i = 0; i < n; i++) {
    const value = nav[i]
    if (isValidNav(value)) points.push({ date: dates[i], nav: value })
  }
  return points
}

export function periodKey(date: string, granularity: Granularity): string {
  if (granularity === "month") return date.slice(0, 7)
  if (granularity === "year") return date.slice(0, 4)
  return date.slice(0, 10)
}

/** Returns per day, calendar month or calendar year, oldest first. `tradeDates` count into `trades`. */
export function periodReturns(
  points: readonly NavPoint[],
  granularity: Granularity,
  base: number | null,
  tradeDates: readonly string[] = [],
): PeriodStat[] {
  const tradesByPeriod = new Map<string, number>()
  for (const date of tradeDates) {
    const key = periodKey(date, granularity)
    tradesByPeriod.set(key, (tradesByPeriod.get(key) ?? 0) + 1)
  }
  const out: PeriodStat[] = []
  let previousEnd = isValidNav(base) ? base : null
  let i = 0
  while (i < points.length) {
    const key = periodKey(points[i].date, granularity)
    let j = i
    while (j < points.length && periodKey(points[j].date, granularity) === key) j++
    const slice = points.slice(i, j)
    i = j
    const last = slice[slice.length - 1]
    if (previousEnd === null && slice.length === 1) {
      previousEnd = last.nav
      continue
    }
    const startNav = previousEnd ?? slice[0].nav
    let peak = startNav
    let maxDrawdown = 0
    for (const p of slice) {
      if (p.nav > peak) peak = p.nav
      maxDrawdown = Math.max(maxDrawdown, 1 - p.nav / peak)
    }
    out.push({
      period: key,
      startDate: slice[0].date,
      endDate: last.date,
      startNav,
      endNav: last.nav,
      return: last.nav / startNav - 1,
      maxDrawdown,
      bars: slice.length,
      trades: tradesByPeriod.get(key) ?? 0,
    })
    previousEnd = last.nav
  }
  return out
}

/**
 * The deepest peak-to-trough fall within the points (the first such when tied), with its recovery.
 * Null for an empty series; depth 0 (peak = trough = the highest point) when the NAV never fell.
 */
export function maxDrawdown(points: readonly NavPoint[]): DrawdownStat | null {
  if (points.length === 0) return null
  let peakIndex = 0
  let best = { depth: 0, peak: 0, trough: 0 }
  for (let i = 0; i < points.length; i++) {
    if (points[i].nav > points[peakIndex].nav) peakIndex = i
    const depth = 1 - points[i].nav / points[peakIndex].nav
    if (depth > best.depth) best = { depth, peak: peakIndex, trough: i }
  }
  if (best.depth === 0) {
    return { depth: 0, peak: points[peakIndex], trough: points[peakIndex], recovery: null, declineBars: 0, durationBars: 0 }
  }
  const peakNav = points[best.peak].nav
  let recovery = -1
  for (let k = best.trough + 1; k < points.length; k++) {
    if (points[k].nav >= peakNav) {
      recovery = k
      break
    }
  }
  return {
    depth: best.depth,
    peak: points[best.peak],
    trough: points[best.trough],
    recovery: recovery >= 0 ? points[recovery] : null,
    declineBars: best.trough - best.peak,
    durationBars: (recovery >= 0 ? recovery : points.length - 1) - best.peak,
  }
}

/** How far the last point sits below the series' highest point so far. Null for an empty series. */
export function currentDrawdown(points: readonly NavPoint[]): CurrentDrawdown | null {
  if (points.length === 0) return null
  let peak = points[0]
  for (const p of points) if (p.nav > peak.nav) peak = p
  return { depth: 1 - points[points.length - 1].nav / peak.nav, peak }
}

/** Total and annualised return over the points, and the win rate / best / worst of `periods`. */
export function returnSummary(
  points: readonly NavPoint[],
  periods: readonly PeriodStat[],
  base: number | null,
): ReturnSummary | null {
  if (points.length === 0) return null
  const hasBase = isValidNav(base)
  const startNav = hasBase ? base : points[0].nav
  const endNav = points[points.length - 1].nav
  const bars = hasBase ? points.length : points.length - 1
  const growth = endNav / startNav
  let best: PeriodStat | null = null
  let worst: PeriodStat | null = null
  let wins = 0
  for (const p of periods) {
    if (p.return > 0) wins++
    if (!best || p.return > best.return) best = p
    if (!worst || p.return < worst.return) worst = p
  }
  return {
    startNav,
    endNav,
    totalReturn: growth - 1,
    bars,
    annualized: bars > 0 ? growth ** (TRADING_DAYS_PER_YEAR / bars) - 1 : null,
    periods: periods.length,
    wins,
    winRate: periods.length ? wins / periods.length : null,
    best,
    worst,
  }
}

export interface DayCell {
  date: string
  day: number
  /** The day's period; null for a weekday without a stored bar in the window (holiday, outside it). */
  stat: PeriodStat | null
}

/**
 * One month (`YYYY-MM`) as a Monday–Friday grid, one row per week; null pads days outside the month.
 * Weekends are left out: A-shares never trade on them, so a stored day is always a weekday.
 */
export function weekdayGrid(month: string, days: readonly PeriodStat[]): (DayCell | null)[][] {
  const year = Number(month.slice(0, 4))
  const monthIndex = Number(month.slice(5, 7)) - 1
  if (!Number.isInteger(year) || monthIndex < 0 || monthIndex > 11) return []
  const byDate = new Map(days.map((d) => [d.period, d]))
  const length = new Date(Date.UTC(year, monthIndex + 1, 0)).getUTCDate()
  const weeks: (DayCell | null)[][] = []
  let week: (DayCell | null)[] | null = null
  for (let day = 1; day <= length; day++) {
    const weekday = new Date(Date.UTC(year, monthIndex, day)).getUTCDay() // 0 = Sunday
    if (weekday === 0 || weekday === 6) continue
    if (!week || weekday === 1) {
      week = Array<DayCell | null>(5).fill(null)
      weeks.push(week)
    }
    const date = `${month}-${String(day).padStart(2, "0")}`
    week[weekday - 1] = { date, day, stat: byDate.get(date) ?? null }
  }
  return weeks
}
