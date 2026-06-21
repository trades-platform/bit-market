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

export interface SectorBoardsResponse {
  category: string
  boards: { code: string; name: string; weight: number | null }[]
}

export async function getSectorBoards(category: string): Promise<SectorBoardsResponse> {
  const { data } = await client.get<SectorBoardsResponse>("/sector/boards", {
    params: { category },
  })
  return data
}
