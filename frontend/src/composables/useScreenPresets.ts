import { ref, type Ref } from "vue"
import axios from "axios"
import type { ScreenerDescriptor, FrequencyOption } from "../api/screening"
import type { Condition, PeriodCond } from "./useConditionBuilder"
import {
  listPresets,
  createPreset,
  overwritePreset,
  deletePreset,
  type ScreenPreset,
  type ScreenPage,
  type PresetCondition,
} from "../api/screeningPresets"

export interface ApplyResult {
  conditions: Condition[]
  warnings: string[]
  // True when the preset had conditions but none survived reconciliation, so
  // the caller should leave the builder at its empty/default state.
  fullyInvalid: boolean
}

export type SaveResult = { ok: true } | { ok: false; reason: "conflict" | "error" }

/**
 * Server-backed quick-select presets for one screening page. Holds the loaded
 * preset list and offers save/overwrite/apply/remove. `apply` reconciles a
 * stored preset against the live catalog (`screeners`/`frequencies`) so a stale
 * preset degrades gracefully with human-readable warnings instead of breaking.
 */
export function useScreenPresets(
  page: ScreenPage,
  screeners: Ref<ScreenerDescriptor[]>,
  frequencies: Ref<FrequencyOption[]>,
  nextId: () => number,
) {
  const presets = ref<ScreenPreset[]>([])
  const loadError = ref("")

  async function load() {
    try {
      presets.value = await listPresets(page)
      loadError.value = ""
    } catch {
      presets.value = []
      loadError.value = "快捷选择加载失败"
    }
  }

  // Strip the builder's ephemeral ids before persisting.
  function serialize(conditions: Condition[]): PresetCondition[] {
    return conditions.map((c) => ({
      screener: c.screener,
      periods: c.periods.map((p) => ({ freq: p.freq, params: { ...p.params } })),
    }))
  }

  async function saveCurrent(name: string, conditions: Condition[]): Promise<SaveResult> {
    try {
      await createPreset(page, name, serialize(conditions))
      await load()
      return { ok: true }
    } catch (e) {
      if (axios.isAxiosError(e) && e.response?.status === 409) {
        return { ok: false, reason: "conflict" }
      }
      return { ok: false, reason: "error" }
    }
  }

  // Overwrite an existing preset by name (used after the user confirms a
  // name-collision). Reloads first if the preset isn't in the cached list.
  async function overwriteByName(name: string, conditions: Condition[]): Promise<SaveResult> {
    let target = presets.value.find((p) => p.name === name)
    if (!target) {
      await load()
      target = presets.value.find((p) => p.name === name)
    }
    if (!target) return { ok: false, reason: "error" }
    try {
      await overwritePreset(target.id, { conditions: serialize(conditions) })
      await load()
      return { ok: true }
    } catch {
      return { ok: false, reason: "error" }
    }
  }

  function reconcile(stored: PresetCondition[]): ApplyResult {
    const out: Condition[] = []
    const warnings = new Set<string>()
    const freqValues = new Set(frequencies.value.map((f) => f.value))
    const fallbackFreq = freqValues.has("1d") ? "1d" : frequencies.value[0]?.value ?? "1d"

    for (const sc of stored) {
      const desc = screeners.value.find((s) => s.name === sc.screener)
      if (!desc) {
        warnings.add(`已忽略不存在的筛选指标「${sc.screener}」`)
        continue
      }
      const specs = desc.params
      const multiFreq = desc.frequencies.length > 0
      const allowedFreqs = new Set(
        desc.supported_frequencies.length ? desc.supported_frequencies : freqValues,
      )
      const screenerFallbackFreq = allowedFreqs.has("1d")
        ? "1d"
        : [...allowedFreqs][0] ?? fallbackFreq
      const periods: PeriodCond[] = []
      for (const p of sc.periods ?? []) {
        const params: Record<string, unknown> = {}
        for (const spec of specs) {
          if (p.params && spec.name in p.params) {
            params[spec.name] = p.params[spec.name]
          } else {
            params[spec.name] = spec.default
            warnings.add(`「${desc.label}」新增参数「${spec.label}」已使用默认值`)
          }
        }
        if (p.params) {
          for (const key of Object.keys(p.params)) {
            if (!specs.some((s) => s.name === key)) {
              warnings.add(`「${desc.label}」已移除失效参数「${key}」`)
            }
          }
        }
        let freq = p.freq
        if (multiFreq) {
          freq = fallbackFreq
        } else if (!freqValues.has(freq) || !allowedFreqs.has(freq)) {
          warnings.add(`「${desc.label}」不支持周期「${freq}」，已回退为默认周期`)
          freq = screenerFallbackFreq
        }
        periods.push({ id: nextId(), freq, params })
      }
      if (!periods.length) {
        warnings.add(`已忽略无周期的「${desc.label}」`)
        continue
      }
      out.push({ id: nextId(), screener: sc.screener, periods })
    }

    return {
      conditions: out,
      warnings: [...warnings],
      fullyInvalid: stored.length > 0 && out.length === 0,
    }
  }

  function apply(id: number): ApplyResult {
    const preset = presets.value.find((p) => p.id === id)
    if (!preset) return { conditions: [], warnings: ["快捷选择不存在"], fullyInvalid: true }
    return reconcile(preset.conditions ?? [])
  }

  async function remove(id: number): Promise<boolean> {
    try {
      await deletePreset(id)
      await load()
      return true
    } catch {
      return false
    }
  }

  return { presets, loadError, load, saveCurrent, overwriteByName, apply, remove }
}
