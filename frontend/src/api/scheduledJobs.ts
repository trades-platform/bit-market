import client from "./client"

export type TriggerKind = "fixed_time" | "windowed" | "after_job"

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
  run_requested_at: string | null
  created_at: string | null
  updated_at: string | null
}

export interface ScheduledJobCreate {
  name: string
  job_name: string
  code: string | null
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

/** One operator-editable `params` field, used to render a structured input. */
export type JobParamType = "string" | "int" | "float" | "bool" | "enum" | "int_pair"

/** One choice of an `enum` param: the value stored, and how it reads. */
export interface JobParamOption {
  value: string
  label: string
}

export interface JobParamField {
  name: string
  label: string
  type: JobParamType
  required: boolean
  default: unknown
  options: JobParamOption[]
  placeholder: string
  help: string
}

/**
 * How a job presents one matched instrument.
 *
 * Declared by the job so the presentation lives with the code that produces the
 * payload; the alert feed and the email renderer both read this rather than each
 * keeping their own list, which would drift silently.
 *
 * `name` is the payload key that decides whether the field renders at all.
 * `template` optionally composes the cell from several keys as `{key}`
 * placeholders — a finding usually needs its qualifier beside it ("上轨" says
 * nothing about the timeframe it was reached on).
 */
export interface JobHitField {
  name: string
  label: string
  template: string
}

export interface JobNameChoice {
  name: string
  /** The job in a few characters, for a list. `description` explains it in full. */
  label: string
  description: string
  /**
   * How a new job of this kind names itself, over its own params, written as
   * `{param}` placeholders. Empty means the label alone names it.
   */
  name_template: string
  requires_code: boolean
  supports_group: boolean
  params: JobParamField[]
  hit_fields: JobHitField[]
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

export async function runScheduledJob(id: number): Promise<ScheduledJob> {
  const { data } = await client.post<ScheduledJob>(`/scheduled-jobs/${id}/run`)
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
