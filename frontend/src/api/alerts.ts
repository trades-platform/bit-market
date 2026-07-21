import client from "./client"

export interface Alert {
  id: number
  job_id: number | null
  job_name: string | null
  job_display_name: string | null
  created_at: string
  read_at: string | null
  payload: Record<string, unknown>
}

export async function listAlerts(params?: {
  unreadOnly?: boolean
  start?: string
  end?: string
  limit?: number
  offset?: number
}): Promise<Alert[]> {
  const { data } = await client.get<Alert[]>("/alerts", {
    params: {
      unread_only: params?.unreadOnly ?? false,
      start: params?.start || undefined,
      end: params?.end || undefined,
      limit: params?.limit ?? 50,
      offset: params?.offset ?? 0,
    },
  })
  return data
}

export async function unreadAlertCount(): Promise<number> {
  const { data } = await client.get<{ count: number }>("/alerts/unread-count")
  return data.count
}

export async function markAlertRead(id: number): Promise<Alert> {
  const { data } = await client.post<Alert>(`/alerts/${id}/read`)
  return data
}

export async function markAllAlertsRead(): Promise<number> {
  const { data } = await client.post<{ updated: number }>("/alerts/read-all")
  return data.updated
}

export async function clearReadAlerts(): Promise<number> {
  const { data } = await client.post<{ updated: number }>("/alerts/clear-read")
  return data.updated
}

export async function deleteAlert(id: number): Promise<void> {
  await client.delete(`/alerts/${id}`)
}
