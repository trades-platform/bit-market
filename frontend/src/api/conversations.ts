import client from "./client"

export type ConversationMode = "quick" | "deep"

export interface ConversationSummary {
  id: number
  title: string
  mode: ConversationMode
  updated_at: string | null
}

export interface ConversationMessage {
  role: "user" | "assistant"
  content: string
}

export interface ConversationDetail extends ConversationSummary {
  instrument_ids: number[]
  messages: ConversationMessage[]
  created_at: string | null
}

export async function listConversations(): Promise<ConversationSummary[]> {
  const { data } = await client.get<ConversationSummary[]>("/conversations")
  return data
}

export async function getConversation(id: number): Promise<ConversationDetail> {
  const { data } = await client.get<ConversationDetail>(`/conversations/${id}`)
  return data
}

export async function updateConversation(
  id: number,
  payload: { title?: string; mode?: ConversationMode },
): Promise<ConversationDetail> {
  const { data } = await client.patch<ConversationDetail>(`/conversations/${id}`, payload)
  return data
}

export async function deleteConversation(id: number): Promise<void> {
  await client.delete(`/conversations/${id}`)
}
