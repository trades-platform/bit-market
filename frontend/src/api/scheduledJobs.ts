import client from "./client"

export type TriggerKind = "fixed_time" | "windowed"

export interface ScheduledJob {
  id: number
  name: string
  job_name: string
  code: string | null
  frequency: string
  trigger_kind: TriggerKind
  trigger_params: Record<string, unknown>
  params: Record<string, unknown>
  channels: string[]
  enabled: boolean
  last_state: Record<string, unknown> | null
  last_run_at: string | null
  created_at: string | null
  updated_at: string | null
}

export interface ScheduledJobCreate {
  name: string
  job_name: string
  code: string
  frequency: string
  trigger_kind: TriggerKind
  trigger_params: Record<string, unknown>
  params: Record<string, unknown>
  channels: string[]
  enabled: boolean
}

export type ScheduledJobUpdate = Partial<ScheduledJobCreate>

export interface JobRun {
  id: number
  job_id: number
  started_at: string
  finished_at: string | null
  status: string
  duration_ms: number | null
  error: string | null
}

export interface JobNameChoice {
  name: string
  description: string
}

export interface SchedulerMeta {
  job_names: JobNameChoice[]
  channels: string[]
  frequencies: string[]
  trigger_kinds: TriggerKind[]
}

export async function getSchedulerMeta(): Promise<SchedulerMeta> {
  const { data } = await client.get<SchedulerMeta>("/scheduled-jobs/meta")
  return data
}

export async function listScheduledJobs(): Promise<ScheduledJob[]> {
  const { data } = await client.get<ScheduledJob[]>("/scheduled-jobs")
  return data
}

export async function createScheduledJob(payload: ScheduledJobCreate): Promise<ScheduledJob> {
  const { data } = await client.post<ScheduledJob>("/scheduled-jobs", payload)
  return data
}

export async function updateScheduledJob(
  id: number,
  payload: ScheduledJobUpdate,
): Promise<ScheduledJob> {
  const { data } = await client.put<ScheduledJob>(`/scheduled-jobs/${id}`, payload)
  return data
}

export async function enableScheduledJob(id: number): Promise<ScheduledJob> {
  const { data } = await client.post<ScheduledJob>(`/scheduled-jobs/${id}/enable`)
  return data
}

export async function disableScheduledJob(id: number): Promise<ScheduledJob> {
  const { data } = await client.post<ScheduledJob>(`/scheduled-jobs/${id}/disable`)
  return data
}

export async function deleteScheduledJob(id: number): Promise<void> {
  await client.delete(`/scheduled-jobs/${id}`)
}

export async function listJobRuns(id: number, limit = 20): Promise<JobRun[]> {
  const { data } = await client.get<JobRun[]>(`/scheduled-jobs/${id}/runs`, {
    params: { limit },
  })
  return data
}
