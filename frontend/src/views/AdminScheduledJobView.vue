<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue"
import { AxiosError } from "axios"
import {
  type JobNameChoice,
  type JobParamField,
  type JobRun,
  type ScheduledJob,
  type ScheduledJobCreate,
  type SchedulerMeta,
  type TriggerKind,
  createScheduledJob,
  deleteScheduledJob,
  disableScheduledJob,
  enableScheduledJob,
  getSchedulerMeta,
  listJobRuns,
  listScheduledJobs,
  runScheduledJob,
  updateScheduledJob,
} from "../api/scheduledJobs"
import JobParamsEditor from "../components/scheduler/JobParamsEditor.vue"
import TriggerParamsEditor from "../components/scheduler/TriggerParamsEditor.vue"
import GroupCombobox from "../components/scheduler/GroupCombobox.vue"
import { type Group, listGroups } from "../api/groups"
import { ALL_INTERVALS } from "../components/chart/intervals"
import { formatLocalDateTime } from "../utils/datetime"

interface JobForm {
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

/** The period a form starts at, and the one it falls back to when a trigger cannot step on its own. */
const DEFAULT_FREQUENCY = "5m"

/** Sensible starting `trigger_params` for a kind so the structured editor has data. */
function defaultTriggerParams(kind: TriggerKind, frequency: string): Record<string, unknown> {
  if (kind === "windowed") {
    return {
      sessions: [
        ["09:30", "11:30"],
        ["13:00", "15:00"],
      ],
      every: frequency,
      offset: "-5s",
      days: "weekdays",
    }
  }
  if (kind === "after_job") {
    return {}
  }
  return { time: "15:05", days: "weekdays" }
}

const TRIGGER_KIND_LABELS: Record<string, string> = {
  fixed_time: "固定时间",
  windowed: "时段循环",
  after_job: "顺序运行（父任务完成后）",
}
function triggerKindLabel(kind: string): string {
  return TRIGGER_KIND_LABELS[kind] ?? kind
}

function emptyForm(): JobForm {
  return {
    name: "",
    job_name: "",
    code: "",
    frequency: DEFAULT_FREQUENCY,
    trigger_kind: "fixed_time",
    trigger_params: defaultTriggerParams("fixed_time", DEFAULT_FREQUENCY),
    params: {},
    channels: [],
    enabled: true,
  }
}

const meta = ref<SchedulerMeta | null>(null)
const jobs = ref<ScheduledJob[]>([])
const groups = ref<Group[]>([])
const loading = ref(false)
const error = ref("")

// A windowed trigger steps on the job's K-line period, so it can only be offered
// periods that are step durations. Derived from the grammar the scheduler parses
// (`parse_duration`: an integer followed by s/m/h) rather than by listing
// `1d`/`1w`/`1M`: the period list is served by the API from `core_data.Frequency`,
// so the form does not own it, and a period added there that is not a duration
// has to exclude itself. `fixed_time` and `after_job` derive no clock from the
// period and are offered all of them.
//
// No sign: `parse_duration` accepts one because an *offset* may be negative
// (`-5s` fires early), but a period never is, and `windowed_points` refuses a
// non-positive step anyway. Matching only positives states the rule here.
const STEPPABLE_PERIOD_RE = /^\d+[smh]$/
const allFrequencies = computed(() => meta.value?.frequencies ?? [])
function periodsFor(kind: TriggerKind): string[] {
  if (kind !== "windowed") return allFrequencies.value
  return allFrequencies.value.filter((f) => STEPPABLE_PERIOD_RE.test(f))
}

// Reset a period the new trigger cannot step on rather than refuse the switch:
// the operator changed the trigger deliberately, and the period is the field
// with a safe fallback. Callers must apply this *before* `defaultTriggerParams`,
// which copies the period straight into a windowed `every`.
function periodAfterKindChange(kind: TriggerKind, current: string): string {
  if (kind !== "windowed" || STEPPABLE_PERIOD_RE.test(current)) return current
  return DEFAULT_FREQUENCY
}

// --- List search & filters ---
const search = ref("")
const statusFilter = ref<"all" | "enabled" | "disabled">("all")
const jobNameFilter = ref("")
const frequencyFilter = ref("")

const filteredJobs = computed(() => {
  const q = search.value.trim().toLowerCase()
  return jobs.value.filter((job) => {
    if (statusFilter.value === "enabled" && !job.enabled) return false
    if (statusFilter.value === "disabled" && job.enabled) return false
    if (jobNameFilter.value && job.job_name !== jobNameFilter.value) return false
    if (frequencyFilter.value && job.frequency !== frequencyFilter.value) return false
    if (q) {
      const hay = `${job.name} ${job.code ?? ""} ${job.job_name} ${job.frequency}`.toLowerCase()
      if (!hay.includes(q)) return false
    }
    return true
  })
})

// Order the filtered jobs as a parent→child tree so `after_job` children render
// nested under their parent (DFS: each child immediately follows its parent).
// A child whose parent isn't in the visible set falls back to a root, and a
// cycle/orphan sweep surfaces anything not reached, so filtering never hides a
// job. `depth` drives indentation; `parentName` (resolved across *all* jobs)
// labels the chain even when the parent is filtered out.
const jobTree = computed(() => {
  const list = filteredJobs.value
  const visibleIds = new Set(list.map((j) => j.id))
  const nameById = new Map(jobs.value.map((j) => [j.id, j.name] as const))

  const parentIdOf = (job: ScheduledJob): number | null => {
    if (job.trigger_kind !== "after_job") return null
    const pid = job.trigger_params?.parent_id
    return typeof pid === "number" ? pid : null
  }

  const childrenByParent = new Map<number, ScheduledJob[]>()
  const roots: ScheduledJob[] = []
  for (const job of list) {
    const pid = parentIdOf(job)
    if (pid !== null && visibleIds.has(pid)) {
      const arr = childrenByParent.get(pid) ?? []
      arr.push(job)
      childrenByParent.set(pid, arr)
    } else {
      roots.push(job)
    }
  }

  const ordered: ScheduledJob[] = []
  const depth: Record<number, number> = {}
  const parentName: Record<number, string> = {}
  // Visible-tree parent edge (only set when the child nests under a visible
  // parent), so collapse can hide a whole subtree by walking ancestors.
  const treeParent: Record<number, number> = {}
  const hasChildren = new Set<number>()
  const visited = new Set<number>()
  const visit = (job: ScheduledJob, d: number): void => {
    if (visited.has(job.id)) return
    visited.add(job.id)
    depth[job.id] = d
    const pid = parentIdOf(job)
    if (pid !== null) parentName[job.id] = nameById.get(pid) ?? `#${pid}`
    ordered.push(job)
    const kids = childrenByParent.get(job.id) ?? []
    if (kids.length > 0) hasChildren.add(job.id)
    for (const child of kids) {
      treeParent[child.id] = job.id
      visit(child, d + 1)
    }
  }
  for (const root of roots) visit(root, 0)
  // Cycle / orphan safety: surface anything the root walk didn't reach.
  for (const job of list) if (!visited.has(job.id)) visit(job, 0)

  return { ordered, depth, parentName, treeParent, hasChildren }
})

// Parent ids whose `after_job` children are collapsed (hidden) in the list.
const collapsedParents = ref<Set<number>>(new Set())
function toggleCollapse(id: number): void {
  const next = new Set(collapsedParents.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  collapsedParents.value = next
}
function jobHasChildren(id: number): boolean {
  return jobTree.value.hasChildren.has(id)
}
function isCollapsed(id: number): boolean {
  return collapsedParents.value.has(id)
}

const displayJobs = computed(() => {
  const { ordered, treeParent } = jobTree.value
  const collapsed = collapsedParents.value
  if (collapsed.size === 0) return ordered
  // Hide a job if any ancestor in the visible tree is collapsed.
  return ordered.filter((job) => {
    let pid: number | undefined = treeParent[job.id]
    while (pid !== undefined) {
      if (collapsed.has(pid)) return false
      pid = treeParent[pid]
    }
    return true
  })
})
function jobDepth(id: number): number {
  return jobTree.value.depth[id] ?? 0
}
function jobParentName(id: number): string | null {
  return jobTree.value.parentName[id] ?? null
}
// True when an after_job child points at a parent that no longer exists, so the
// chain can never fire — surfaced as a warning rather than silently dangling.
function jobParentMissing(job: ScheduledJob): boolean {
  if (job.trigger_kind !== "after_job") return false
  const pid = job.trigger_params?.parent_id
  return typeof pid === "number" && !jobs.value.some((j) => j.id === pid)
}

function resetFilters(): void {
  search.value = ""
  statusFilter.value = "all"
  jobNameFilter.value = ""
  frequencyFilter.value = ""
}

const createForm = reactive<JobForm>(emptyForm())
const creating = ref(false)
const showCreateForm = ref(false)

const editingId = ref<number | null>(null)
const editForm = reactive<JobForm>(emptyForm())
const savingEdit = ref(false)

// Each form offers what its own trigger kind can use; the two are edited at the
// same time and need not agree.
const createFrequencyOptions = computed(() => periodsFor(createForm.trigger_kind))
const editFrequencyOptions = computed(() => {
  const offered = periodsFor(editForm.trigger_kind)
  // A stored row can hold a period its own trigger cannot step on -- only
  // reachable through the API, never through this form. Keep it in the list so
  // the operator sees what the row actually says and can change it, rather than
  // a blank select that saves to a refusal they cannot explain.
  if (offered.includes(editForm.frequency)) return offered
  return [...offered, editForm.frequency]
})

const runsByJob = reactive<Record<number, JobRun[]>>({})
const expandedJob = ref<number | null>(null)

function describeError(err: unknown, fallback: string): string {
  if (err instanceof AxiosError) {
    const detail = err.response?.data?.detail
    if (typeof detail === "string") return detail
    if (Array.isArray(detail) && detail.length > 0) {
      const messages = detail
        .map((item) => {
          const loc = Array.isArray(item?.loc) ? item.loc[item.loc.length - 1] : undefined
          const msg = typeof item?.msg === "string" ? item.msg : ""
          return loc ? `${loc}: ${msg}` : msg
        })
        .filter(Boolean)
      if (messages.length > 0) return messages.join("；")
    }
  }
  return fallback
}

function jobSpec(jobName: string): JobNameChoice | undefined {
  return meta.value?.job_names.find((j) => j.name === jobName)
}

const createJobDescription = computed(() => jobSpec(createForm.job_name)?.description ?? "")

/** A job's short label, falling back to its identifier.
 *
 * The fallback is for a row whose job is no longer registered -- the identifier
 * is all that alert and run records keep, and showing it beats showing nothing.
 * A registered job always has a label; `JobRegistry.register` refuses one
 * without.
 */
function jobLabel(jobName: string): string {
  return jobSpec(jobName)?.label || jobName
}

/** Seed `params` from the selected job's declared defaults. */
function defaultParams(jobName: string): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const field of jobSpec(jobName)?.params ?? []) {
    if (field.default !== null && field.default !== undefined) {
      out[field.name] = Array.isArray(field.default) ? [...field.default] : field.default
    }
  }
  return out
}

const createParamFields = computed(() => jobSpec(createForm.job_name)?.params ?? [])
const editParamFields = computed(() => jobSpec(editForm.job_name)?.params ?? [])
const createRequiresCode = computed(() => jobSpec(createForm.job_name)?.requires_code ?? true)
const editRequiresCode = computed(() => jobSpec(editForm.job_name)?.requires_code ?? true)
const createSupportsGroup = computed(() => jobSpec(createForm.job_name)?.supports_group ?? false)
const editSupportsGroup = computed(() => jobSpec(editForm.job_name)?.supports_group ?? false)

// The dedicated group picker owns ``group_id`` for group-capable jobs, so hide
// it from the generic params editor to avoid a duplicate raw-number input.
function visibleParamFields(fields: JobParamField[], supportsGroup: boolean): JobParamField[] {
  return supportsGroup ? fields.filter((f) => f.name !== "group_id") : fields
}
const createVisibleParamFields = computed(() =>
  visibleParamFields(createParamFields.value, createSupportsGroup.value),
)
const editVisibleParamFields = computed(() =>
  visibleParamFields(editParamFields.value, editSupportsGroup.value),
)

function selectedGroupId(form: JobForm): number | "" {
  const v = form.params.group_id
  return typeof v === "number" ? v : ""
}

// Any universe target set in params (group / instrument type / explicit codes).
// A group-capable job must target a single code OR a universe, never both.
function hasUniverseTarget(form: JobForm): boolean {
  const p = form.params
  const byGroup = typeof p.group_id === "number"
  const byType = typeof p.scope_type === "string" && p.scope_type.trim() !== ""
  const byCodes = Array.isArray(p.codes) && p.codes.length > 0
  return byGroup || byType || byCodes
}

// Groups are chosen in two steps — instrument type, then a group of that type —
// so etf / stock / … never crowd one flat list.
type GroupType = Group["type"]
const GROUP_TYPE_LABELS: Record<string, string> = {
  etf: "ETF",
  cn_stock: "A 股",
  hk_stock: "港股",
  us_stock: "美股",
  futures: "期货",
  sector: "板块",
}
const createGroupType = ref<GroupType | "">("")
const editGroupType = ref<GroupType | "">("")

// Only offer types that actually have groups, in a stable label order.
const groupTypeOptions = computed(() => {
  const present = new Set(groups.value.map((g) => g.type))
  return Object.keys(GROUP_TYPE_LABELS)
    .filter((t) => present.has(t as GroupType))
    .map((t) => ({ value: t as GroupType, label: GROUP_TYPE_LABELS[t] }))
})

function groupsOfType(type: GroupType | ""): Group[] {
  return type ? groups.value.filter((g) => g.type === type) : []
}
function groupTypeOf(groupId: number | ""): GroupType | "" {
  if (groupId === "") return ""
  return groups.value.find((g) => g.id === groupId)?.type ?? ""
}

/** How a timeframe reads. Derived from the shared interval list rather than a
 * table of its own, so a job's name says `日K` exactly as its alerts and the
 * chart do -- the alert feed builds its own map from the same source. */
const FREQ_LABELS: Record<string, string> = Object.fromEntries(
  ALL_INTERVALS.map((iv) => [iv.value, iv.label]),
)

/** A param as it reads: an enum by its label, anything else by its value. */
function paramText(spec: JobNameChoice, name: string, value: unknown): string {
  const field = spec.params.find((f) => f.name === name)
  // An unset param is not an absent one: the job falls back to its declared
  // default, so a name built from it has to say the same thing or it describes
  // a job that does not exist. Clearing 均线周期 still runs MA20, and the name
  // outlives the form that produced it.
  const set = value !== null && value !== undefined && value !== ""
  const effective = set ? value : field?.default
  if (effective === null || effective === undefined) return ""
  const raw = String(effective)
  return field?.options.find((o) => o.value === raw)?.label ?? raw
}

/**
 * The name we propose for a new job: what it watches, on what timeframe, and
 * what it does to it.
 *
 * This follows the convention the operator already writes by hand ("科技ETF 布林
 * 上轨触碰"), so a proposed name sits in the list beside the older ones without
 * looking machine-made. The parts come from different places: the target and the
 * timeframe are on the form, the rest is the job's own `name_template` -- only
 * the job knows which of its params say what it watches (`band`) and which
 * merely tune it (`tolerance`). A job with no template is named by its label
 * alone.
 *
 * Empty when no job is selected yet; the caller then shows nothing rather than
 * a half-formed name.
 */
const suggestedCreateName = computed(() => {
  const spec = jobSpec(createForm.job_name)
  if (!spec) return ""

  const groupName = groups.value.find((g) => g.id === selectedGroupId(createForm))?.name
  const scopeType = createForm.params.scope_type
  // Narrowest target first: a group-capable job offers a code *or* a universe,
  // and a code is the more specific of the two. `code` is only a target where
  // the form actually offers the field -- a scan-only job renders a note there
  // instead, and any leftover value is not something the operator can see.
  const code = createSupportsGroup.value || createRequiresCode.value ? createForm.code.trim() : ""
  const target =
    code || groupName || (scopeType ? paramText(spec, "scope_type", scopeType) : "")

  const what = spec.name_template
    ? spec.name_template.replace(/\{(\w+)\}/g, (_m, key: string) =>
        paramText(spec, key, createForm.params[key]),
      )
    : spec.label

  // Only for a job that declares a template. Those without one -- the scanning
  // jobs -- fix their own timeframes in code and read every one of them on each
  // run, whatever the row says, so the row's frequency is a trigger cadence.
  // Naming such a row "5分 趋势连涨跌扫描" would state something false, and a
  // name is read instead of the definition. Both facts follow from the same
  // distinction, so reusing `name_template` keeps one rule rather than adding a
  // second flag that could disagree with it.
  //
  // Unknown frequencies fall back to the raw value: the list comes from
  // `core_data.Frequency` through the API, so one added there but not to
  // `ALL_INTERVALS` would otherwise drop out of the name unnoticed.
  const timeframe = spec.name_template
    ? FREQ_LABELS[createForm.frequency] || createForm.frequency
    : ""

  return [target, timeframe, what].filter(Boolean).join(" ")
})

// Switching the type invalidates any previously chosen group of another type.
function onGroupTypeChange(form: JobForm, typeRef: "create" | "edit", raw: string): void {
  const type = raw as GroupType | ""
  if (typeRef === "create") createGroupType.value = type
  else editGroupType.value = type
  delete form.params.group_id
}

// A code, a `codes` list and a group/scope are mutually exclusive targets:
// choosing one clears the others (a group and a scope still combine).
function setGroup(form: JobForm, id: number | ""): void {
  if (id === "") {
    delete form.params.group_id
  } else {
    form.params.group_id = id
    form.code = ""
    delete form.params.codes
  }
}
// Only a user's pick of a non-empty scope clears the conflicting targets; a
// watcher would also fire when startEdit loads a job that holds both.
function onParamsChange(form: JobForm, next: Record<string, unknown>): void {
  const prevScope = form.params.scope_type
  const nextScope = next.scope_type
  if (nextScope !== prevScope && typeof nextScope === "string" && nextScope.trim() !== "") {
    if (form === createForm ? createSupportsGroup.value : editSupportsGroup.value) {
      form.code = ""
    }
    const cleaned = { ...next }
    delete cleaned.codes
    form.params = cleaned
    return
  }
  form.params = next
}
function onCodeInput(form: JobForm, supportsGroup: boolean): void {
  // Entering a code clears any universe target so the two never conflict.
  if (supportsGroup && form.code.trim()) {
    delete form.params.group_id
    delete form.params.scope_type
    delete form.params.codes
  }
}

// Candidate parents for an after_job chain (id + name only).
const parentJobOptions = computed(() => jobs.value.map((j) => ({ id: j.id, name: j.name })))

function buildPayload(form: JobForm, requiresCode: boolean, supportsGroup: boolean): ScheduledJobCreate {
  // An after_job chain is defined solely by its parent reference; drop any
  // clock-trigger leftovers (days/sessions/…) so switching from another kind
  // never persists stray, ignored keys.
  const triggerParams =
    form.trigger_kind === "after_job"
      ? form.trigger_params.parent_id != null
        ? { parent_id: form.trigger_params.parent_id }
        : {}
      : form.trigger_params
  // A group-capable job may target a single code OR a group (in params); a
  // strict per-code job always sends its code; a pure universe job sends none.
  const code =
    requiresCode || supportsGroup ? form.code.trim() || null : null
  return {
    name: form.name.trim(),
    job_name: form.job_name,
    code,
    frequency: form.frequency,
    trigger_kind: form.trigger_kind,
    trigger_params: triggerParams,
    params: form.params,
    channels: [...form.channels],
    enabled: form.enabled,
  }
}

async function load(): Promise<void> {
  loading.value = true
  error.value = ""
  try {
    const [m, list] = await Promise.all([getSchedulerMeta(), listScheduledJobs()])
    meta.value = m
    jobs.value = list
    // Group picker source for group-capable jobs; failure is non-fatal.
    try {
      groups.value = await listGroups()
    } catch {
      groups.value = []
    }
    if (!createForm.job_name && m.job_names.length > 0) {
      createForm.job_name = m.job_names[0].name
      createForm.params = defaultParams(createForm.job_name)
    }
  } catch (err) {
    error.value = describeError(err, "加载任务列表失败")
  } finally {
    loading.value = false
  }
}

function onCreateJobNameChange(): void {
  createForm.params = defaultParams(createForm.job_name)
  createGroupType.value = ""
  if (!createRequiresCode.value) createForm.code = ""
}

function onCreateTriggerKindChange(): void {
  createForm.frequency = periodAfterKindChange(createForm.trigger_kind, createForm.frequency)
  createForm.trigger_params = defaultTriggerParams(createForm.trigger_kind, createForm.frequency)
}

function onEditTriggerKindChange(): void {
  editForm.frequency = periodAfterKindChange(editForm.trigger_kind, editForm.frequency)
  editForm.trigger_params = defaultTriggerParams(editForm.trigger_kind, editForm.frequency)
}

function toggleChannel(form: JobForm, channel: string): void {
  const idx = form.channels.indexOf(channel)
  if (idx === -1) form.channels.push(channel)
  else form.channels.splice(idx, 1)
}

async function submitCreate(): Promise<void> {
  error.value = ""
  const payload = buildPayload(createForm, createRequiresCode.value, createSupportsGroup.value)
  // Submitting an empty name accepts the one shown as the placeholder. It is a
  // placeholder and not a pre-filled value on purpose: pre-filling has to know
  // whether the field is "still untouched" to keep following the form, and that
  // flag is wrong in both directions -- it overwrites a name the operator typed
  // and then cleared, or freezes on a target they since changed.
  if (!payload.name) payload.name = suggestedCreateName.value
  if (!payload.name || !payload.job_name) {
    error.value = "请填写任务名称并选择任务类型"
    return
  }
  if (createRequiresCode.value && !payload.code) {
    error.value = "请填写标的代码"
    return
  }
  if (createSupportsGroup.value) {
    const hasUniverse = hasUniverseTarget(createForm)
    if (!payload.code && !hasUniverse) {
      error.value = "请填写标的代码，或选择分组/类型"
      return
    }
    if (payload.code && hasUniverse) {
      error.value = "标的代码与分组/类型只能二选一"
      return
    }
  }
  if (payload.trigger_kind === "after_job" && !payload.trigger_params.parent_id) {
    error.value = "请选择父任务"
    return
  }
  creating.value = true
  try {
    await createScheduledJob(payload)
    Object.assign(createForm, emptyForm())
    createGroupType.value = ""
    if (meta.value && meta.value.job_names.length > 0) {
      createForm.job_name = meta.value.job_names[0].name
      createForm.params = defaultParams(createForm.job_name)
    }
    await load()
    showCreateForm.value = false
  } catch (err) {
    error.value = describeError(err, "创建任务失败")
  } finally {
    creating.value = false
  }
}

function startEdit(job: ScheduledJob): void {
  editingId.value = job.id
  Object.assign(editForm, {
    name: job.name,
    job_name: job.job_name,
    code: job.code ?? "",
    frequency: job.frequency,
    trigger_kind: job.trigger_kind,
    trigger_params: { ...job.trigger_params },
    params: { ...job.params },
    channels: [...job.channels],
    enabled: job.enabled,
  })
  // Preselect the type filter from the currently targeted group (if any).
  editGroupType.value = groupTypeOf(selectedGroupId(editForm))
}

function cancelEdit(): void {
  editingId.value = null
}

async function submitEdit(): Promise<void> {
  if (editingId.value === null) return
  error.value = ""
  const payload = buildPayload(editForm, editRequiresCode.value, editSupportsGroup.value)
  if (editRequiresCode.value && !payload.code) {
    error.value = "请填写标的代码"
    return
  }
  if (editSupportsGroup.value) {
    const hasUniverse = hasUniverseTarget(editForm)
    if (!payload.code && !hasUniverse) {
      error.value = "请填写标的代码，或选择分组/类型"
      return
    }
    if (payload.code && hasUniverse) {
      error.value = "标的代码与分组/类型只能二选一"
      return
    }
  }
  if (payload.trigger_kind === "after_job" && !payload.trigger_params.parent_id) {
    error.value = "请选择父任务"
    return
  }
  savingEdit.value = true
  try {
    await updateScheduledJob(editingId.value, payload)
    editingId.value = null
    await load()
  } catch (err) {
    error.value = describeError(err, "保存任务失败")
  } finally {
    savingEdit.value = false
  }
}

async function toggleEnabled(job: ScheduledJob): Promise<void> {
  error.value = ""
  try {
    if (job.enabled) await disableScheduledJob(job.id)
    else await enableScheduledJob(job.id)
    await load()
  } catch (err) {
    error.value = describeError(err, "切换状态失败")
  }
}

async function runNow(job: ScheduledJob): Promise<void> {
  if (!window.confirm(`立即运行 “${job.name}”？约 1 分钟内执行，可在“运行记录”查看结果。`)) return
  error.value = ""
  try {
    await runScheduledJob(job.id)
  } catch (err) {
    error.value = describeError(err, "触发立即运行失败")
  }
}

async function remove(job: ScheduledJob): Promise<void> {
  if (!window.confirm(`删除任务 “${job.name}”？`)) return
  error.value = ""
  try {
    await deleteScheduledJob(job.id)
    await load()
  } catch (err) {
    error.value = describeError(err, "删除任务失败")
  }
}

async function toggleRuns(job: ScheduledJob): Promise<void> {
  if (expandedJob.value === job.id) {
    expandedJob.value = null
    return
  }
  expandedJob.value = job.id
  try {
    runsByJob[job.id] = await listJobRuns(job.id, 10)
  } catch (err) {
    error.value = describeError(err, "加载运行记录失败")
  }
}

function formatTime(value: string | null): string {
  return formatLocalDateTime(value)
}

onMounted(() => {
  void load()
})
</script>

<template>
  <div>
    <header class="mb-4">
      <p class="text-sm text-gray-500">
        管理后台定时/间隔执行的监控任务。任务在独立的调度进程中运行，编辑后约 1 分钟内生效。
      </p>
    </header>

    <p v-if="error" class="mb-4 rounded bg-red-50 px-3 py-2 text-sm text-red-700">{{ error }}</p>

    <!-- Create form -->
    <section class="mb-8 overflow-hidden rounded-lg border border-gray-200">
      <button
        type="button"
        class="flex w-full items-center justify-between px-4 py-3 text-left text-sm font-medium text-gray-900 hover:bg-gray-50"
        @click="showCreateForm = !showCreateForm"
      >
        <span class="flex items-center gap-2"><span class="text-blue-600">＋</span>新建任务</span>
        <span class="text-xs text-gray-400">{{ showCreateForm ? "收起 ▲" : "展开 ▼" }}</span>
      </button>
      <div v-show="showCreateForm" class="border-t border-gray-100 p-4">
        <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
        <label class="block text-sm">
          <span class="text-gray-700">任务名称</span>
          <input
            v-model="createForm.name"
            type="text"
            :placeholder="suggestedCreateName || '例如：沪深300 日K MA20下方连续'"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
          />
        </label>
        <label class="block text-sm">
          <span class="text-gray-700">任务类型</span>
          <select
            v-model="createForm.job_name"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
            @change="onCreateJobNameChange"
          >
            <option v-for="j in meta?.job_names ?? []" :key="j.name" :value="j.name">
              {{ j.label }}
            </option>
          </select>
          <!-- Below the control, not inside the option: a description runs to 160
               characters, which a `<select>` cannot wrap and the operator needs
               before configuring the job, not after. -->
          <span v-if="createJobDescription" class="mt-1 block text-xs text-gray-500">
            {{ createJobDescription }}
          </span>
        </label>
        <template v-if="createSupportsGroup">
          <label class="block text-sm">
            <span class="text-gray-700">标的代码</span>
            <input
              v-model="createForm.code"
              type="text"
              placeholder="例如：000300（与分组二选一）"
              class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
              @input="onCodeInput(createForm, true)"
            />
          </label>
          <label class="block text-sm">
            <span class="text-gray-700">或监控分组</span>
            <div class="mt-1 flex gap-2">
              <select
                :value="createGroupType"
                class="w-28 shrink-0 rounded border border-gray-300 px-2 py-2 text-sm"
                @change="onGroupTypeChange(createForm, 'create', ($event.target as HTMLSelectElement).value)"
              >
                <option value="">类型…</option>
                <option v-for="t in groupTypeOptions" :key="t.value" :value="t.value">
                  {{ t.label }}
                </option>
              </select>
              <GroupCombobox
                :groups="groupsOfType(createGroupType)"
                :model-value="selectedGroupId(createForm)"
                :disabled="!createGroupType"
                @update:model-value="setGroup(createForm, $event)"
              />
            </div>
          </label>
        </template>
        <label v-else-if="createRequiresCode" class="block text-sm">
          <span class="text-gray-700">标的代码</span>
          <input
            v-model="createForm.code"
            type="text"
            placeholder="例如：000300"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
          />
        </label>
        <div v-else class="block text-sm">
          <span class="text-gray-700">标的代码</span>
          <p class="mt-1 rounded border border-dashed border-gray-200 px-3 py-2 text-xs text-gray-400">
            该任务按类型/分组批量扫描，无需指定单个代码。
          </p>
        </div>
        <label class="block text-sm">
          <span class="text-gray-700">K线周期</span>
          <select
            v-model="createForm.frequency"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
          >
            <option v-for="f in createFrequencyOptions" :key="f" :value="f">{{ f }}</option>
          </select>
        </label>
        <label class="block text-sm">
          <span class="text-gray-700">触发方式</span>
          <select
            v-model="createForm.trigger_kind"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
            @change="onCreateTriggerKindChange"
          >
            <option v-for="k in meta?.trigger_kinds ?? []" :key="k" :value="k">{{ triggerKindLabel(k) }}</option>
          </select>
        </label>
        <div class="block text-sm">
          <span class="text-gray-700">通知渠道</span>
          <div class="mt-1 flex flex-wrap gap-3">
            <label
              v-for="c in meta?.channels ?? []"
              :key="c"
              class="flex items-center gap-1 text-sm text-gray-700"
            >
              <input
                type="checkbox"
                :checked="createForm.channels.includes(c)"
                @change="toggleChannel(createForm, c)"
              />
              {{ c }}
            </label>
          </div>
        </div>
        <div class="block text-sm md:col-span-2">
          <span class="text-gray-700">触发参数</span>
          <div class="mt-1">
            <TriggerParamsEditor
              v-model="createForm.trigger_params"
              :trigger-kind="createForm.trigger_kind"
              :frequency="createForm.frequency"
              :jobs="parentJobOptions"
            />
          </div>
        </div>
        <div class="block text-sm md:col-span-2">
          <span class="text-gray-700">任务参数</span>
          <div class="mt-1">
            <JobParamsEditor
              :model-value="createForm.params"
              :fields="createVisibleParamFields"
              @update:model-value="onParamsChange(createForm, $event)"
            />
          </div>
        </div>
      </div>
      <div class="mt-4 flex items-center gap-3">
        <label class="flex items-center gap-1 text-sm text-gray-700">
          <input v-model="createForm.enabled" type="checkbox" /> 启用
        </label>
        <button
          type="button"
          :disabled="creating"
          class="rounded bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
          @click="submitCreate"
        >
          {{ creating ? "创建中…" : "创建任务" }}
        </button>
        <button
          type="button"
          class="rounded border border-gray-300 px-4 py-2 text-sm text-gray-600"
          @click="showCreateForm = false"
        >
          收起
        </button>
      </div>
      </div>
    </section>

    <!-- Job list -->
    <section>
      <h3 class="mb-3 text-sm font-medium text-gray-900">任务列表</h3>
      <div class="mb-4 flex flex-wrap items-center gap-2">
        <input
          v-model="search"
          type="search"
          placeholder="搜索名称 / 代码 / 类型…"
          class="w-56 rounded border border-gray-300 px-3 py-2 text-sm"
        />
        <select
          v-model="statusFilter"
          class="rounded border border-gray-300 px-3 py-2 text-sm"
        >
          <option value="all">全部状态</option>
          <option value="enabled">启用</option>
          <option value="disabled">停用</option>
        </select>
        <select
          v-model="jobNameFilter"
          class="rounded border border-gray-300 px-3 py-2 text-sm"
        >
          <option value="">全部类型</option>
          <option v-for="j in meta?.job_names ?? []" :key="j.name" :value="j.name">{{ j.label }}</option>
        </select>
        <select
          v-model="frequencyFilter"
          class="rounded border border-gray-300 px-3 py-2 text-sm"
        >
          <option value="">全部周期</option>
          <!-- Every period a stored row can hold, not the ones a form may offer:
               this filters existing jobs, and a job saved at a period one
               trigger kind cannot use must still be findable. -->
          <option v-for="f in allFrequencies" :key="f" :value="f">{{ f }}</option>
        </select>
        <button
          type="button"
          class="rounded border border-gray-300 px-3 py-2 text-sm text-gray-700"
          @click="resetFilters"
        >
          重置
        </button>
        <span class="ml-auto text-xs text-gray-400">共 {{ filteredJobs.length }} / {{ jobs.length }} 条</span>
      </div>
      <p v-if="loading" class="text-sm text-gray-500">加载中…</p>
      <p v-else-if="jobs.length === 0" class="text-sm text-gray-500">暂无任务。</p>
      <p v-else-if="filteredJobs.length === 0" class="text-sm text-gray-500">没有匹配的任务。</p>
      <ul v-else class="space-y-3">
        <li
          v-for="job in displayJobs"
          :key="job.id"
          class="rounded-lg border border-gray-200 p-4"
          :class="jobDepth(job.id) > 0 ? 'border-l-4 border-l-blue-300 bg-blue-50/30' : ''"
          :style="{ marginLeft: jobDepth(job.id) * 1.5 + 'rem' }"
        >
          <div class="flex flex-wrap items-start justify-between gap-3">
            <div>
              <div class="flex items-center gap-2">
                <button
                  v-if="jobHasChildren(job.id)"
                  type="button"
                  class="flex h-5 w-5 items-center justify-center rounded text-xs text-gray-500 hover:bg-gray-100"
                  :title="isCollapsed(job.id) ? '展开子任务' : '折叠子任务'"
                  @click="toggleCollapse(job.id)"
                >
                  {{ isCollapsed(job.id) ? "▶" : "▼" }}
                </button>
                <span class="font-medium text-gray-900">{{ job.name }}</span>
                <span
                  class="rounded px-2 py-0.5 text-xs"
                  :class="job.enabled ? 'bg-green-100 text-green-700' : 'bg-gray-100 text-gray-500'"
                >
                  {{ job.enabled ? "启用" : "停用" }}
                </span>
              </div>
              <div v-if="jobParentMissing(job)" class="mt-1 text-xs text-red-600">
                ⚠ 父任务已删除，本任务不会被触发
              </div>
              <div v-else-if="jobParentName(job.id)" class="mt-1 text-xs text-blue-600">
                ↳ 接在「{{ jobParentName(job.id) }}」完成后运行
              </div>
              <div class="mt-1 text-xs text-gray-500">
                {{ jobLabel(job.job_name) }} · {{ job.code ?? "批量" }} · {{ job.frequency }} ·
                {{ triggerKindLabel(job.trigger_kind) }} · 渠道：{{ job.channels.join(", ") || "无" }}
              </div>
              <!-- The identifier stays on the row: it is what `job_runs`, the
                   logs and every error message name, so an operator holding one
                   must still be able to find the job here. -->
              <div class="mt-0.5 font-mono text-[11px] text-gray-400">{{ job.job_name }}</div>
              <div class="mt-1 text-xs text-gray-400">上次运行：{{ formatTime(job.last_run_at) }}</div>
            </div>
            <div class="flex flex-wrap gap-2">
              <button
                type="button"
                class="rounded border border-gray-300 px-3 py-1 text-xs text-gray-700"
                @click="toggleRuns(job)"
              >
                运行记录
              </button>
              <button
                v-if="job.enabled"
                type="button"
                class="rounded border border-blue-300 px-3 py-1 text-xs text-blue-600"
                @click="runNow(job)"
              >
                立即运行
              </button>
              <button
                type="button"
                class="rounded border border-gray-300 px-3 py-1 text-xs text-gray-700"
                @click="toggleEnabled(job)"
              >
                {{ job.enabled ? "停用" : "启用" }}
              </button>
              <button
                type="button"
                class="rounded border border-gray-300 px-3 py-1 text-xs text-gray-700"
                @click="startEdit(job)"
              >
                编辑
              </button>
              <button
                type="button"
                class="rounded border border-red-300 px-3 py-1 text-xs text-red-600"
                @click="remove(job)"
              >
                删除
              </button>
            </div>
          </div>

          <!-- Runs -->
          <div v-if="expandedJob === job.id" class="mt-3 border-t border-gray-100 pt-3">
            <p v-if="!runsByJob[job.id] || runsByJob[job.id].length === 0" class="text-xs text-gray-500">
              暂无运行记录。
            </p>
            <table v-else class="w-full text-left text-xs">
              <thead class="text-gray-500">
                <tr>
                  <th class="py-1 pr-3">开始</th>
                  <th class="py-1 pr-3">状态</th>
                  <th class="py-1 pr-3">耗时</th>
                  <th class="py-1">错误</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="run in runsByJob[job.id]" :key="run.id" class="border-t border-gray-50">
                  <td class="py-1 pr-3">{{ formatTime(run.started_at) }}</td>
                  <td class="py-1 pr-3">{{ run.status }}</td>
                  <td class="py-1 pr-3">{{ run.duration_ms ?? "—" }} ms</td>
                  <td class="py-1 text-red-600">{{ run.error ?? "" }}</td>
                </tr>
              </tbody>
            </table>
          </div>

          <!-- Edit form -->
          <div v-if="editingId === job.id" class="mt-4 border-t border-gray-100 pt-4">
            <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
              <label class="block text-sm">
                <span class="text-gray-700">任务名称</span>
                <input
                  v-model="editForm.name"
                  type="text"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
                />
              </label>
              <label class="block text-sm">
                <span class="text-gray-700">任务类型</span>
                <select
                  v-model="editForm.job_name"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
                >
                  <option v-for="j in meta?.job_names ?? []" :key="j.name" :value="j.name">
                    {{ j.label }}
                  </option>
                </select>
              </label>
              <template v-if="editSupportsGroup">
                <label class="block text-sm">
                  <span class="text-gray-700">标的代码</span>
                  <input
                    v-model="editForm.code"
                    type="text"
                    placeholder="例如：000300（与分组二选一）"
                    class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
                    @input="onCodeInput(editForm, true)"
                  />
                </label>
                <label class="block text-sm">
                  <span class="text-gray-700">或监控分组</span>
                  <div class="mt-1 flex gap-2">
                    <select
                      :value="editGroupType"
                      class="w-28 shrink-0 rounded border border-gray-300 px-2 py-2 text-sm"
                      @change="onGroupTypeChange(editForm, 'edit', ($event.target as HTMLSelectElement).value)"
                    >
                      <option value="">类型…</option>
                      <option v-for="t in groupTypeOptions" :key="t.value" :value="t.value">
                        {{ t.label }}
                      </option>
                    </select>
                    <GroupCombobox
                      :groups="groupsOfType(editGroupType)"
                      :model-value="selectedGroupId(editForm)"
                      :disabled="!editGroupType"
                      @update:model-value="setGroup(editForm, $event)"
                    />
                  </div>
                </label>
              </template>
              <label v-else-if="editRequiresCode" class="block text-sm">
                <span class="text-gray-700">标的代码</span>
                <input
                  v-model="editForm.code"
                  type="text"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
                />
              </label>
              <div v-else class="block text-sm">
                <span class="text-gray-700">标的代码</span>
                <p class="mt-1 rounded border border-dashed border-gray-200 px-3 py-2 text-xs text-gray-400">
                  该任务按类型/分组批量扫描，无需指定单个代码。
                </p>
              </div>
              <label class="block text-sm">
                <span class="text-gray-700">K线周期</span>
                <select
                  v-model="editForm.frequency"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
                >
                  <option v-for="f in editFrequencyOptions" :key="f" :value="f">{{ f }}</option>
                </select>
              </label>
              <label class="block text-sm">
                <span class="text-gray-700">触发方式</span>
                <select
                  v-model="editForm.trigger_kind"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
                  @change="onEditTriggerKindChange"
                >
                  <option v-for="k in meta?.trigger_kinds ?? []" :key="k" :value="k">{{ triggerKindLabel(k) }}</option>
                </select>
              </label>
              <div class="block text-sm">
                <span class="text-gray-700">通知渠道</span>
                <div class="mt-1 flex flex-wrap gap-3">
                  <label
                    v-for="c in meta?.channels ?? []"
                    :key="c"
                    class="flex items-center gap-1 text-sm text-gray-700"
                  >
                    <input
                      type="checkbox"
                      :checked="editForm.channels.includes(c)"
                      @change="toggleChannel(editForm, c)"
                    />
                    {{ c }}
                  </label>
                </div>
              </div>
              <div class="block text-sm">
                <span class="text-gray-700">触发参数</span>
                <div class="mt-1">
                  <TriggerParamsEditor
                    v-model="editForm.trigger_params"
                    :trigger-kind="editForm.trigger_kind"
                    :frequency="editForm.frequency"
                    :jobs="parentJobOptions"
                    :current-id="editingId ?? undefined"
                  />
                </div>
              </div>
              <div class="block text-sm">
                <span class="text-gray-700">任务参数</span>
                <div class="mt-1">
                  <JobParamsEditor
                    :model-value="editForm.params"
                    :fields="editVisibleParamFields"
                    @update:model-value="onParamsChange(editForm, $event)"
                  />
                </div>
              </div>
            </div>
            <div class="mt-3 flex items-center gap-3">
              <label class="flex items-center gap-1 text-sm text-gray-700">
                <input v-model="editForm.enabled" type="checkbox" /> 启用
              </label>
              <button
                type="button"
                :disabled="savingEdit"
                class="rounded bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
                @click="submitEdit"
              >
                {{ savingEdit ? "保存中…" : "保存" }}
              </button>
              <button
                type="button"
                class="rounded border border-gray-300 px-4 py-2 text-sm text-gray-700"
                @click="cancelEdit"
              >
                取消
              </button>
            </div>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>
