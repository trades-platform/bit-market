import client from "./client"

export type InstrumentType = "etf" | "cn_stock" | "hk_stock" | "us_stock" | "futures"

export interface Instrument {
  id: number
  type: InstrumentType
  code: string
  name: string
}

export interface InstrumentCreate {
  type: InstrumentType
  code: string
  name: string
}

export interface InstrumentUpdate {
  name: string
}

export async function listInstruments(type?: InstrumentType): Promise<Instrument[]> {
  const { data } = await client.get<Instrument[]>("/instruments", {
    params: type ? { type } : undefined,
  })
  return data
}

export async function createInstrument(payload: InstrumentCreate): Promise<Instrument> {
  const { data } = await client.post<Instrument>("/instruments", payload)
  return data
}

export async function updateInstrument(id: number, payload: InstrumentUpdate): Promise<Instrument> {
  const { data } = await client.put<Instrument>(`/instruments/${id}`, payload)
  return data
}

export async function deleteInstrument(id: number): Promise<void> {
  await client.delete(`/instruments/${id}`)
}
