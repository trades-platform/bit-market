import client from "./client"

export type EmailSecurity = "none" | "starttls" | "ssl"

export interface EmailConfig {
  id: number
  name: string
  smtp_host: string
  smtp_port: number
  smtp_username: string
  password_hint: string
  security: EmailSecurity
  smtp_from: string
  recipients: string[]
  is_default: boolean
  updated_at: string | null
}

export interface EmailConfigCreate {
  name: string
  smtp_host?: string
  smtp_port?: number
  smtp_username?: string
  smtp_password?: string
  security?: EmailSecurity
  smtp_from?: string
  recipients?: string[]
  is_default?: boolean
}

export interface EmailConfigUpdate {
  name?: string
  smtp_host?: string
  smtp_port?: number
  smtp_username?: string
  // Omit or leave blank to keep the stored password; supply a value to replace it.
  smtp_password?: string
  security?: EmailSecurity
  smtp_from?: string
  recipients?: string[]
  is_default?: boolean
}

export interface EmailTestResult {
  ok: boolean
  message: string
}

export async function listEmailConfigs(): Promise<EmailConfig[]> {
  const { data } = await client.get<EmailConfig[]>("/email-configs")
  return data
}

export async function createEmailConfig(
  payload: EmailConfigCreate,
): Promise<EmailConfig> {
  const { data } = await client.post<EmailConfig>("/email-configs", payload)
  return data
}

export async function updateEmailConfig(
  id: number,
  payload: EmailConfigUpdate,
): Promise<EmailConfig> {
  const { data } = await client.put<EmailConfig>(`/email-configs/${id}`, payload)
  return data
}

export async function deleteEmailConfig(id: number): Promise<void> {
  await client.delete(`/email-configs/${id}`)
}

export async function setDefaultEmailConfig(id: number): Promise<EmailConfig> {
  const { data } = await client.post<EmailConfig>(`/email-configs/${id}/default`)
  return data
}

export async function testEmailConfig(
  id: number,
  to?: string,
): Promise<EmailTestResult> {
  const { data } = await client.post<EmailTestResult>(
    `/email-configs/${id}/test`,
    { to: to || undefined },
  )
  return data
}
