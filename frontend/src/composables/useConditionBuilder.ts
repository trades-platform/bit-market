import type { Ref } from "vue"
import { ref } from "vue"
import type { ScreenerDescriptor, ScreenerParamSpec, FrequencyOption } from "../api/screening"

// One indicator period: a frequency plus that indicator's range params.
export interface PeriodCond {
  id: number
  freq: string
  params: Record<string, unknown>
}

// One condition: an indicator with one or more periods. A screen result is the
// intersection (AND) of every indicator × period condition.
export interface Condition {
  id: number
  screener: string
  periods: PeriodCond[]
}

/**
 * The screening condition builder shared by every screening page (A股/港股/美股,
 * 期货, ETF, 板块). Holds the reactive `conditions` array and the factory/edit
 * helpers the 筛选 dialog binds to. Pass in the page's `screeners` and
 * `frequencies` catalog refs so defaults track the live catalog.
 */
export function useConditionBuilder(
  screeners: Ref<ScreenerDescriptor[]>,
  frequencies: Ref<FrequencyOption[]>,
) {
  const conditions = ref<Condition[]>([])
  let condUid = 0
  // Shared monotonic id source. Exposed so helpers that build conditions
  // outside this composable (e.g. applying a saved preset) draw from the same
  // counter and never collide with ids minted by addCondition/addPeriod.
  function nextId(): number {
    return ++condUid
  }

  function screenerParams(name: string): ScreenerParamSpec[] {
    return screeners.value.find((s) => s.name === name)?.params ?? []
  }
  function defaultParams(name: string): Record<string, unknown> {
    const row: Record<string, unknown> = {}
    for (const p of screenerParams(name)) row[p.name] = p.default
    return row
  }
  function allowedFreqs(name: string): string[] {
    const supported = screeners.value.find((s) => s.name === name)?.supported_frequencies ?? []
    return supported.length ? supported : frequencies.value.map((f) => f.value)
  }
  function defaultFreq(name: string): string {
    const allowed = allowedFreqs(name)
    return allowed.includes("1d") ? "1d" : allowed[0] ?? "1d"
  }
  // A multi-frequency screener (e.g. 趋势象限) fetches its own fixed frequencies and
  // ignores the per-period freq, so the UI locks the selector for it.
  function isMultiFreq(name: string): boolean {
    return (screeners.value.find((s) => s.name === name)?.frequencies.length ?? 0) > 0
  }
  function multiFreqLabel(name: string): string {
    const d = screeners.value.find((s) => s.name === name)
    if (!d?.frequencies.length) return ""
    return d.frequencies
      .map((v) => frequencies.value.find((f) => f.value === v)?.label ?? v)
      .join("+")
  }
  function makePeriod(screener: string): PeriodCond {
    return { id: nextId(), freq: defaultFreq(screener), params: defaultParams(screener) }
  }
  function makeCondition(screener: string): Condition {
    return { id: nextId(), screener, periods: [makePeriod(screener)] }
  }
  function addCondition() {
    const first = screeners.value[0]?.name
    if (!first) return
    conditions.value.push(makeCondition(first))
  }
  function removeCondition(id: number) {
    conditions.value = conditions.value.filter((c) => c.id !== id)
  }
  function changeScreener(cond: Condition, name: string) {
    cond.screener = name
    // Param shape differs per indicator, so reseed each period's range.
    const allowed = new Set(allowedFreqs(name))
    for (const p of cond.periods) {
      p.params = defaultParams(name)
      if (!allowed.has(p.freq)) p.freq = defaultFreq(name)
    }
  }
  function addPeriod(cond: Condition) {
    cond.periods.push(makePeriod(cond.screener))
  }
  function removePeriod(cond: Condition, id: number) {
    if (cond.periods.length <= 1) return
    cond.periods = cond.periods.filter((p) => p.id !== id)
  }

  return {
    conditions,
    nextId,
    screenerParams,
    allowedFreqs,
    defaultParams,
    defaultFreq,
    isMultiFreq,
    multiFreqLabel,
    makePeriod,
    makeCondition,
    addCondition,
    removeCondition,
    changeScreener,
    addPeriod,
    removePeriod,
  }
}
