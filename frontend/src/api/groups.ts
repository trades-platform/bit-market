import client from "./client"
import type { Instrument, InstrumentType } from "./instruments"

export interface Group {
  id: number
  type: InstrumentType
  name: string
}

// group_id -> instrument_ids, the compact membership map for one user.
export type GroupMemberships = Record<number, number[]>

export async function listGroups(type?: InstrumentType): Promise<Group[]> {
  const { data } = await client.get<Group[]>("/groups", {
    params: type ? { type } : undefined,
  })
  return data
}

export async function createGroup(name: string, type: InstrumentType): Promise<Group> {
  const { data } = await client.post<Group>("/groups", { name, type })
  return data
}

export async function deleteGroup(id: number): Promise<void> {
  await client.delete(`/groups/${id}`)
}

export async function listGroupInstruments(groupId: number): Promise<Instrument[]> {
  const { data } = await client.get<Instrument[]>(`/groups/${groupId}/instruments`)
  return data
}

export async function listMemberships(): Promise<GroupMemberships> {
  const { data } = await client.get<GroupMemberships>("/groups/memberships")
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
