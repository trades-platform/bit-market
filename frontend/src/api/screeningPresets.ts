import client from "./client"

// A screening page that owns its own preset namespace. Mirrors the backend
// `ScreenPage` literal; `sector` exists server-side but has no builder UI.
export type ScreenPage = "stock" | "futures" | "etf" | "sector"

// One stored condition. Deliberately id-free: the builder's local `id` uids are
// ephemeral, so presets persist only the meaningful shape and the composable
// re-mints ids on apply.
export interface PresetPeriod {
  freq: string
  params: Record<string, unknown>
}
export interface PresetCondition {
  screener: string
  periods: PresetPeriod[]
}

export interface ScreenPreset {
  id: number
  page: ScreenPage
  name: string
  conditions: PresetCondition[]
}

export async function listPresets(page: ScreenPage): Promise<ScreenPreset[]> {
  const { data } = await client.get<ScreenPreset[]>("/screening/presets", { params: { page } })
  return data
}

export async function createPreset(
  page: ScreenPage,
  name: string,
  conditions: PresetCondition[],
): Promise<ScreenPreset> {
  const { data } = await client.post<ScreenPreset>("/screening/presets", { page, name, conditions })
  return data
}

export async function overwritePreset(
  id: number,
  payload: { name?: string; conditions?: PresetCondition[] },
): Promise<ScreenPreset> {
  const { data } = await client.put<ScreenPreset>(`/screening/presets/${id}`, payload)
  return data
}

export async function deletePreset(id: number): Promise<void> {
  await client.delete(`/screening/presets/${id}`)
}
