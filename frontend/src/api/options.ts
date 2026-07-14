import client from "./client"

export interface OptionSyncResult {
  added: number
  kept: number
  removed: number
  total: number
}

export interface OptionContract {
  code: string
  name: string
  strike: string
}

export interface OptionExpiry {
  month: string
  calls: OptionContract[]
  puts: OptionContract[]
}

export interface UnderlyingChain {
  underlying: string
  expiries: OptionExpiry[]
}

export interface OptionChain {
  underlyings: UnderlyingChain[]
}

// The first sync after (re)start builds tdx's option inventory via a paged
// ex_list sweep (~130 round trips; cached 7 days afterward), so allow well
// beyond the axios client's 10s default.
export async function syncOptions(): Promise<OptionSyncResult> {
  const { data } = await client.post<OptionSyncResult>("/options/sync", undefined, {
    timeout: 90000,
  })
  return data
}

export async function getOptionsChain(): Promise<OptionChain> {
  const { data } = await client.get<OptionChain>("/options/chain")
  return data
}
