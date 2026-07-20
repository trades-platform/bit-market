import client from "./client"

export type LlmProtocol = "openai" | "anthropic"

export interface LlmProvider {
  id: number
  name: string
  type: string
  protocol: LlmProtocol
  base_url: string
  model: string
  temperature: number
  system_prompt: string
  is_default: boolean
  enabled: boolean
  key_hint: string
}

export interface LlmProviderCreate {
  name: string
  type: string
  protocol: LlmProtocol
  base_url: string
  api_key: string
  model: string
  temperature: number
  system_prompt: string
  is_default: boolean
  enabled: boolean
}

export interface ConnectivityTestRequest {
  protocol: LlmProtocol
  base_url: string
  api_key: string
  model: string
}

export interface ConnectivityTestResult {
  ok: boolean
  status: number | null
  message: string
  tool_support: "yes" | "no" | "unknown"
}

// On update, omit api_key (or send blank) to preserve the stored key.
export type LlmProviderUpdate = Partial<Omit<LlmProviderCreate, "api_key">> & {
  api_key?: string
}

export async function listLlmProviders(): Promise<LlmProvider[]> {
  const { data } = await client.get<LlmProvider[]>("/llm-providers")
  return data
}

export async function createLlmProvider(payload: LlmProviderCreate): Promise<LlmProvider> {
  const { data } = await client.post<LlmProvider>("/llm-providers", payload)
  return data
}

export async function updateLlmProvider(
  id: number,
  payload: LlmProviderUpdate,
): Promise<LlmProvider> {
  const { data } = await client.put<LlmProvider>(`/llm-providers/${id}`, payload)
  return data
}

export async function setDefaultLlmProvider(id: number): Promise<LlmProvider> {
  const { data } = await client.post<LlmProvider>(`/llm-providers/${id}/default`)
  return data
}

export async function deleteLlmProvider(id: number): Promise<void> {
  await client.delete(`/llm-providers/${id}`)
}

export async function testLlmProviderDraft(
  payload: ConnectivityTestRequest,
): Promise<ConnectivityTestResult> {
  const { data } = await client.post<ConnectivityTestResult>("/llm-providers/test", payload)
  return data
}

export async function testLlmProviderSaved(id: number): Promise<ConnectivityTestResult> {
  const { data } = await client.post<ConnectivityTestResult>(`/llm-providers/${id}/test`)
  return data
}
