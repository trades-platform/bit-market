import client from "./client"

export interface HkConnectSyncResult {
  created: number
  linked: number
  skipped: number
  total: number
  group: string
}

export async function syncHkConnect(): Promise<HkConnectSyncResult> {
  const { data } = await client.post<HkConnectSyncResult>("/hk-connect/sync")
  return data
}
