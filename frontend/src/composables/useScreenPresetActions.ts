import { ref, type Ref } from "vue"
import type { Condition } from "./useConditionBuilder"
import type { useScreenPresets } from "./useScreenPresets"

type Presets = ReturnType<typeof useScreenPresets>

/**
 * UI glue shared by every screening page's preset bar. Wraps the pure
 * save/overwrite/apply/remove helpers from `useScreenPresets` with the common
 * prompt/confirm flow and reconciliation-warning banner state, so each view
 * binds the same four handlers instead of copy-pasting them.
 *
 * Pass the page's `conditions` ref and a `canRun` guard; the returned handlers
 * map 1:1 onto `<ScreenPresetBar>`'s @apply/@save/@remove/@dismiss events.
 */
export function useScreenPresetActions(
  presets: Presets,
  conditions: Ref<Condition[]>,
  canRun: Ref<boolean>,
) {
  const presetWarnings = ref<string[]>([])
  const presetFullyInvalid = ref(false)

  function onApplyPreset(id: number) {
    const r = presets.apply(id)
    conditions.value = r.conditions
    presetWarnings.value = r.warnings
    presetFullyInvalid.value = r.fullyInvalid
  }

  async function onSavePreset() {
    if (!canRun.value) return
    const name = window.prompt("快捷选择名称")?.trim()
    if (!name) return
    const res = await presets.saveCurrent(name, conditions.value)
    if (res.ok) return
    if (res.reason === "conflict") {
      if (window.confirm(`已存在名为「${name}」的快捷选择，是否覆盖？`)) {
        await presets.overwriteByName(name, conditions.value)
      }
    } else {
      window.alert("保存失败，请稍后重试。")
    }
  }

  async function onRemovePreset(id: number) {
    if (window.confirm("删除该快捷选择？")) await presets.remove(id)
  }

  function dismissPresetBanner() {
    presetWarnings.value = []
    presetFullyInvalid.value = false
  }

  return {
    presetWarnings,
    presetFullyInvalid,
    onApplyPreset,
    onSavePreset,
    onRemovePreset,
    dismissPresetBanner,
  }
}
