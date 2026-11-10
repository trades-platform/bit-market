import client from "./client"

export type InstrumentType = "etf" | "cn_stock" | "hk_stock" | "us_stock" | "futures" | "sector"

export interface Instrument {
  id: number
  type: InstrumentType
  code: string
  name: string
}

export interface InstrumentTypeCount {
  type: InstrumentType
  count: number
}

export interface InstrumentPageResponse {
  items: Instrument[]
  total: number
  page: number
  page_size: number
  type_counts: InstrumentTypeCount[]
}

export interface InstrumentPageQuery {
  type?: InstrumentType
  q?: string
  group_filter?: "all" | "none" | string
  page?: number
  page_size?: number
  /** `relevance` (with `q`): code equal > code prefix > name prefix > other match, ranked before
   *  the page is cut. Default `id`. */
  sort?: "id" | "relevance"
  /** Within a rank, this type first — a preference, not a filter. */
  prefer_type?: InstrumentType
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

export async function listInstrumentPage(
  query: InstrumentPageQuery = {},
  signal?: AbortSignal,
): Promise<InstrumentPageResponse> {
  const params: Record<string, string | number> = {}
  if (query.type) params.type = query.type
  if (query.q) params.q = query.q
  if (query.group_filter) params.group_filter = query.group_filter
  if (query.page !== undefined) params.page = query.page
  if (query.page_size !== undefined) params.page_size = query.page_size
  if (query.sort) params.sort = query.sort
  if (query.prefer_type) params.prefer_type = query.prefer_type
  const { data } = await client.get<InstrumentPageResponse>("/instruments/page", {
    params,
    signal,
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

// One-click import of an A-share index's constituents as cn_stock instruments.
export interface ImportableIndex {
  code: string
  name: string
}

export interface ImportedGroupInfo {
  id: number
  type: InstrumentType
  name: string
}

export interface ImportIndexResponse {
  group: ImportedGroupInfo | null
  created: number
  skipped: number
  total: number
}

export async function listImportableIndices(): Promise<ImportableIndex[]> {
  const { data } = await client.get<ImportableIndex[]>(
    "/instruments/import-index/options",
  )
  return data
}

export async function importIndexConstituents(
  index: string,
  opts?: { market?: string; groupName?: string },
): Promise<ImportIndexResponse> {
  const { data } = await client.post<ImportIndexResponse>(
    "/instruments/import-index",
    {
      index,
      market: opts?.market ?? "cn_index",
      group_name: opts?.groupName,
    },
  )
  return data
}

// Import all 申万二级 boards' constituent stocks, grouped by board name.
export async function importSectorConstituents(): Promise<ImportIndexResponse> {
  const { data } = await client.post<ImportIndexResponse>(
    "/instruments/import-sector-constituents",
  )
  return data
}

export interface DeleteIndexResponse {
  group: ImportedGroupInfo | null
  deleted: number
  kept: number
  total: number
}

// Tear down an index's tracking: deletes its group and exclusive instruments;
// members shared with other groups are preserved.
export async function deleteIndexConstituents(
  index: string,
  opts?: { groupName?: string },
): Promise<DeleteIndexResponse> {
  const { data } = await client.delete<DeleteIndexResponse>(
    "/instruments/import-index",
    { params: { index, group_name: opts?.groupName } },
  )
  return data
}
