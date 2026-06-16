import client from "./client"

// Mirrors `MemberItem` / `MembersResponse` from `app/api/market.py`.
export interface MemberItem {
  code: string
  name: string
  // Percentage points (e.g. 9.36 = 9.36%). Returned by the backend but not
  // rendered by the constituent dialog; the list preserves its (weight-desc) order.
  weight: number | null
}

export interface MembersResponse {
  code: string
  market: string
  members: MemberItem[]
}

export async function getMembers(code: string, market: string = "cn_etf"): Promise<MembersResponse> {
  const { data } = await client.get<MembersResponse>(`/market/members/${code}`, {
    params: { market },
  })
  return data
}
