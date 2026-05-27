import client from "./client"

export interface LoginResponse {
  access_token: string
  refresh_token: string
  token_type: string
}

export interface RefreshResponse {
  access_token: string
  token_type: string
}

export interface MeResponse {
  username: string
}

export async function loginApi(username: string, password: string): Promise<LoginResponse> {
  const body = new URLSearchParams()
  body.append("username", username)
  body.append("password", password)
  const { data } = await client.post<LoginResponse>("/auth/login", body, {
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
  })
  return data
}

export async function refreshTokenApi(refresh_token: string): Promise<RefreshResponse> {
  const { data } = await client.post<RefreshResponse>("/auth/refresh", { refresh_token })
  return data
}

export async function getMe(): Promise<MeResponse> {
  const { data } = await client.get<MeResponse>("/auth/me")
  return data
}
