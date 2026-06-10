import client from "./client"

export interface SyncResult {
  added: number
  kept: number
  removed: number
  total: number
}

export async function syncFutures(): Promise<SyncResult> {
  const { data } = await client.post<SyncResult>("/futures/sync")
  return data
}
