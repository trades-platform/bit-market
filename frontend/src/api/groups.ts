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

export async function listGroupInstruments(groupId: number, signal?: AbortSignal): Promise<Instrument[]> {
  const { data } = await client.get<Instrument[]>(`/groups/${groupId}/instruments`, { signal })
  return data
}

export async function listMemberships(): Promise<GroupMemberships> {
  const { data } = await client.get<GroupMemberships>("/groups/memberships")
  return data
}

export interface GroupBatchAssignItemInput {
  code: string
  name?: string
}

export interface GroupBatchAssignRequest {
  instrument_type: InstrumentType
  items: GroupBatchAssignItemInput[]
}

export type GroupBatchAssignStatus = "linked" | "created_linked" | "already_linked" | "failed"

export interface GroupBatchAssignItem {
  code: string
  name: string
  status: GroupBatchAssignStatus
  instrument_id: number | null
  error: string | null
}

export interface GroupBatchAssignSummary {
  total: number
  linked: number
  created_linked: number
  already_linked: number
  failed: number
}

export interface GroupBatchAssignResponse {
  group: Group
  summary: GroupBatchAssignSummary
  items: GroupBatchAssignItem[]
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

export async function batchAddInstrumentsToGroup(
  groupId: number,
  payload: GroupBatchAssignRequest,
): Promise<GroupBatchAssignResponse> {
  const { data } = await client.post<GroupBatchAssignResponse>(
    `/groups/${groupId}/instruments/batch`,
    payload,
  )
  return data
}

export async function removeInstrumentFromGroup(
  groupId: number,
  instrumentId: number,
): Promise<void> {
  await client.delete(`/groups/${groupId}/instruments/${instrumentId}`)
}
