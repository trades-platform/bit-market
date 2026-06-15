import client from "./client"

export type PatScope = "read" | "write"

export interface Pat {
  id: number
  name: string
  scope: string
  token_prefix: string
  created_at: string | null
  last_used_at: string | null
  expires_at: string | null
  revoked_at: string | null
}

export interface PatCreate {
  name: string
  scope: PatScope
  expires_days?: number | null
}

export interface PatCreated extends Pat {
  // Plaintext token, returned only once on creation.
  token: string
}

export async function listPats(): Promise<Pat[]> {
  const { data } = await client.get<Pat[]>("/pat")
  return data
}

export async function createPat(payload: PatCreate): Promise<PatCreated> {
  const { data } = await client.post<PatCreated>("/pat", payload)
  return data
}

export async function revokePat(id: number): Promise<void> {
  await client.delete(`/pat/${id}`)
}
