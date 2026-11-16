import client from "./client"
import type { PoolEntry } from "./strategies"

/** A named, ordered instrument list strategies run on (global; order = ranking tie-break order). */
export interface StrategyPool {
  id: number
  name: string
  members: PoolEntry[]
  /** The strategies running on this pool (a pool in use cannot be deleted). */
  used_by: { id: number; name: string }[]
  created_by: number | null
  created_at: string | null
  updated_at: string | null
}

export interface StrategyPoolInput {
  name: string
  members: PoolEntry[]
}

export async function listStrategyPools(): Promise<StrategyPool[]> {
  const { data } = await client.get<StrategyPool[]>("/strategy-pools")
  return data
}

export async function createStrategyPool(payload: StrategyPoolInput): Promise<StrategyPool> {
  const { data } = await client.post<StrategyPool>("/strategy-pools", payload)
  return data
}

export async function updateStrategyPool(id: number, payload: Partial<StrategyPoolInput>): Promise<StrategyPool> {
  const { data } = await client.put<StrategyPool>(`/strategy-pools/${id}`, payload)
  return data
}

export async function deleteStrategyPool(id: number): Promise<void> {
  await client.delete(`/strategy-pools/${id}`)
}
