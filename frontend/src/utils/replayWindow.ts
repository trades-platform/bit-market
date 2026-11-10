/**
 * Cutting a fetched history down to a window. The history API returns the last `days` stored days
 * and says nothing about earlier ones, so a window asks for one day more: getting more than `days`
 * proves earlier history exists, and the extra (oldest) day is dropped here. Fewer or exactly `days`
 * means the response is the whole history, which starts at the strategy's first day.
 */

import type { ReplayView } from "../api/strategies"

export interface WindowedReplay {
  view: ReplayView
  /** The view holds every stored day (so the initial capital is the NAV before its first day). */
  complete: boolean
}

/** The last `days` days of `view` (all of it for `days` null), and whether that is the whole history. */
export function windowReplay(view: ReplayView, days: number | null): WindowedReplay {
  if (days === null || view.dates.length <= days) return { view, complete: true }
  const cut = view.dates.length - days
  const keep = <T>(values: T[]): T[] => values.slice(cut)
  const series: ReplayView["series"] = {}
  const codes: string[] = []
  for (const code of view.codes) {
    const source = view.series[code]
    const sliced = Object.fromEntries(
      Object.entries(source).map(([key, values]) => [key, Array.isArray(values) ? keep(values) : values]),
    ) as typeof source
    // A code is in a day's view when it has a row there (its `shares` is then a number, not null).
    if (sliced.shares.some((s) => s !== null && s !== undefined)) {
      series[code] = sliced
      codes.push(code)
    }
  }
  const first = view.dates[cut]
  const kept = new Set(codes)
  return {
    complete: false,
    view: {
      ...view,
      dates: keep(view.dates),
      nav: keep(view.nav),
      portfolio_value: keep(view.portfolio_value),
      cash: keep(view.cash),
      target_cash_weight: keep(view.target_cash_weight),
      actual_cash_weight: keep(view.actual_cash_weight),
      codes,
      members: view.members.filter((m) => kept.has(m.code)),
      series,
      trades: view.trades.filter((t) => t.date >= first),
    },
  }
}
