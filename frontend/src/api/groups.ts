import client from "./client"
import type { Instrument } from "./instruments"

export interface Group {
  id: number
  name: string
}

export async function listGroups(): Promise<Group[]> {
  const { data } = await client.get<Group[]>("/groups")
  return data
}

export async function createGroup(name: string): Promise<Group> {
  const { data } = await client.post<Group>("/groups", { name })
  return data
}

export async function deleteGroup(id: number): Promise<void> {
  await client.delete(`/groups/${id}`)
}

export async function listGroupInstruments(groupId: number): Promise<Instrument[]> {
  const { data } = await client.get<Instrument[]>(`/groups/${groupId}/instruments`)
  return data
}

export async function addInstrumentToGroup(
  groupId: number,
  instrumentId: number,
): Promise<Instrument> {
  const { data } = await client.post<Instrument>(`/groups/${groupId}/instruments`, {
    instrument_id: instrumentId,
  })
  return data
}

export async function removeInstrumentFromGroup(
  groupId: number,
  instrumentId: number,
): Promise<void> {
  await client.delete(`/groups/${groupId}/instruments/${instrumentId}`)
}
