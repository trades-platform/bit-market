import client from "./client"

export interface SectorSyncResult {
  created: number
  linked: number
  total: number
  categories: Record<string, number>
}

export async function syncSectorInstruments(): Promise<SectorSyncResult> {
  const { data } = await client.post<SectorSyncResult>("/sector/sync")
  return data
}
