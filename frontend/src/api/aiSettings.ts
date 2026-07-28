import client from "./client"

export interface AiSettings {
  max_tool_rounds: number
  tool_timeout_seconds: number
  max_instruments: number
  max_tokens: number
  max_retries: number
  updated_at: string | null
}

export interface AiSettingsUpdate {
  max_tool_rounds?: number
  tool_timeout_seconds?: number
  max_instruments?: number
  max_tokens?: number
  max_retries?: number
}

export async function getAiSettings(): Promise<AiSettings> {
  const { data } = await client.get<AiSettings>("/ai-settings")
  return data
}

export async function updateAiSettings(
  payload: AiSettingsUpdate,
): Promise<AiSettings> {
  const { data } = await client.put<AiSettings>("/ai-settings", payload)
  return data
}
