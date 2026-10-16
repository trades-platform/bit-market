<script setup lang="ts">
import { computed, watch } from "vue"
import type { TriggerKind } from "../../api/scheduledJobs"

// Structured editor for a job's `trigger_params`, so operators pick times and
// sessions instead of hand-writing JSON. The assembled object is the model.
const props = defineProps<{
  triggerKind: TriggerKind
  frequency: string
  jobs?: { id: number; name: string }[]
  currentId?: number
  /** fixed_time: edit HH:MM:SS instead of HH:MM (strategy cutoff schedules fire at e.g. 14:50:20). */
  withSeconds?: boolean
}>()
const model = defineModel<Record<string, unknown>>({ required: true })

const DAY_OPTIONS = [
  { value: "weekdays", label: "工作日 (周一至周五)" },
  { value: "all", label: "每天" },
]

// Candidate parents for an after_job chain: every other job (a job cannot chain
// after itself).
const parentOptions = computed(() =>
  (props.jobs ?? []).filter((j) => j.id !== props.currentId),
)

function patch(next: Record<string, unknown>): void {
  model.value = { ...model.value, ...next }
}

function str(key: string, fallback: string): string {
  const v = model.value[key]
  return v === undefined || v === null ? fallback : String(v)
}

function sessionList(): [string, string][] {
  const s = model.value.sessions
  if (!Array.isArray(s)) return []
  return s.map((p) => [String((p as unknown[])[0] ?? ""), String((p as unknown[])[1] ?? "")])
}

function setSessionPart(i: number, idx: 0 | 1, value: string): void {
  const list = sessionList()
  if (!list[i]) return
  list[i][idx] = value
  patch({ sessions: list })
}

function addSession(): void {
  patch({ sessions: [...sessionList(), ["09:30", "11:30"]] })
}

function removeSession(i: number): void {
  const list = sessionList()
  list.splice(i, 1)
  patch({ sessions: list })
}

// A windowed trigger steps on the job's K-line period; keep `every` in lockstep
// with the chosen frequency so the two never drift apart.
watch(
  () => [props.triggerKind, props.frequency] as const,
  ([kind, freq]) => {
    if (kind === "windowed" && model.value.every !== freq) patch({ every: freq })
  },
  { immediate: true },
)
</script>

<template>
  <div class="space-y-3 text-sm">
    <!-- fixed_time -->
    <template v-if="props.triggerKind === 'fixed_time'">
      <label class="block">
        <span class="text-gray-700">触发时间</span>
        <input
          type="time"
          :step="props.withSeconds ? 1 : undefined"
          :value="str('time', '15:05')"
          class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
          @input="patch({ time: ($event.target as HTMLInputElement).value })"
        />
      </label>
    </template>

    <!-- after_job: run right after a parent job finishes -->
    <template v-else-if="props.triggerKind === 'after_job'">
      <label class="block">
        <span class="text-gray-700">父任务</span>
        <select
          :value="str('parent_id', '')"
          class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
          @change="patch({ parent_id: Number(($event.target as HTMLSelectElement).value) || undefined })"
        >
          <option value="">请选择父任务</option>
          <option v-for="j in parentOptions" :key="j.id" :value="String(j.id)">
            #{{ j.id }} · {{ j.name }}
          </option>
        </select>
        <span class="mt-1 block text-xs text-gray-400">
          父任务无论成功或失败完成后都会立即运行本任务；不再按时钟定时。
        </span>
      </label>
    </template>

    <!-- windowed -->
    <template v-else>
      <div>
        <span class="text-gray-700">交易时段</span>
        <div
          v-for="(session, i) in sessionList()"
          :key="i"
          class="mt-1 flex items-center gap-2"
        >
          <input
            type="time"
            :value="session[0]"
            class="w-full rounded border border-gray-300 px-2 py-1 text-sm"
            @input="setSessionPart(i, 0, ($event.target as HTMLInputElement).value)"
          />
          <span class="text-gray-400">~</span>
          <input
            type="time"
            :value="session[1]"
            class="w-full rounded border border-gray-300 px-2 py-1 text-sm"
            @input="setSessionPart(i, 1, ($event.target as HTMLInputElement).value)"
          />
          <button
            type="button"
            class="rounded border border-gray-300 px-2 py-1 text-xs text-gray-600 hover:bg-gray-50"
            @click="removeSession(i)"
          >
            删除
          </button>
        </div>
        <button
          type="button"
          class="mt-2 rounded border border-gray-300 px-2 py-1 text-xs text-blue-600 hover:bg-blue-50"
          @click="addSession"
        >
          + 添加时段
        </button>
      </div>

      <div class="grid grid-cols-2 gap-3">
        <label class="block">
          <span class="text-gray-700">步进周期</span>
          <input
            :value="props.frequency"
            disabled
            class="mt-1 w-full rounded border border-gray-200 bg-gray-50 px-3 py-2 text-sm text-gray-500"
          />
          <span class="mt-1 block text-xs text-gray-400">跟随上方“K线周期”自动设置</span>
        </label>
        <label class="block">
          <span class="text-gray-700">偏移</span>
          <input
            type="text"
            :value="str('offset', '-5s')"
            placeholder="例如：-5s"
            class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
            @input="patch({ offset: ($event.target as HTMLInputElement).value })"
          />
          <span class="mt-1 block text-xs text-gray-400">相对每根K线收盘的提前/延后量</span>
        </label>
      </div>
    </template>

    <!-- shared: trading days (not applicable to after_job, which has no clock) -->
    <label v-if="props.triggerKind !== 'after_job'" class="block">
      <span class="text-gray-700">生效日</span>
      <select
        :value="str('days', 'weekdays')"
        class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
        @change="patch({ days: ($event.target as HTMLSelectElement).value })"
      >
        <option v-for="opt in DAY_OPTIONS" :key="opt.value" :value="opt.value">
          {{ opt.label }}
        </option>
      </select>
    </label>
  </div>
</template>
