<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue"
import type { EmailConfig } from "../../api/emailConfigs"
import type { Group } from "../../api/groups"
import type { Strategy, StrategyDefinition, StrategyMeta, StrategyTriggerParams } from "../../api/strategies"
import TriggerParamsEditor from "../scheduler/TriggerParamsEditor.vue"
import StrategyPoolEditor, { type PoolValue } from "./StrategyPoolEditor.vue"

// Create/edit form for a whole strategy definition. Saving is the parent's job (it shows the
// server's field message back through `serverError`).
const props = defineProps<{
  meta: StrategyMeta
  groups: Group[]
  emailConfigs: EmailConfig[]
  initial?: Strategy | null
  saving?: boolean
  serverError?: string
}>()
const emit = defineEmits<{ save: [definition: StrategyDefinition]; close: [] }>()

const CLOSE_TRIGGER_TIME = "15:30:00"
const LAST_CUTOFF_FIRE = "14:59:59"

function defaultStart(): string {
  const d = new Date()
  d.setFullYear(d.getFullYear() - 1)
  return d.toISOString().slice(0, 10)
}

/** The schedule time proposed for a signal time: 20 s after a cutoff (never at/after 15:00). */
function proposedTime(signal: string): string {
  if (signal === "close") return CLOSE_TRIGGER_TIME
  const [h, m] = signal.split(":").map(Number)
  const proposed = `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:20`
  return proposed < "15:00:00" ? proposed : LAST_CUTOFF_FIRE
}

const defaults = props.meta.defaults
const source = props.initial
const form = reactive({
  name: source?.name ?? "",
  preset: source?.preset ?? props.meta.presets[0]?.key ?? "",
  start_date: source?.start_date ?? defaultStart(),
  initial_capital: source?.initial_capital ?? 100_000,
  commission_rate: source?.commission_rate ?? defaults.commission_rate ?? 0.00015,
  min_commission: source?.min_commission ?? defaults.min_commission ?? 0,
  slippage_rate: source?.slippage_rate ?? defaults.slippage_rate ?? 0.001,
  lot_size: source?.lot_size ?? defaults.lot_size ?? 100,
  fill_price: source?.fill_price ?? defaults.fill_price ?? "close",
  alert_enabled: source?.alert_enabled ?? false,
  alert_mode: source?.alert_mode ?? defaults.alert_mode ?? "every",
  channels: [...(source?.channels ?? defaults.channels ?? ["db"])],
  enabled: source?.enabled ?? true,
})
const pool = ref<PoolValue>({
  kind: source?.pool_kind ?? "preset",
  groupId: source?.group_id ?? null,
  codes: source ? source.pool_codes.map((e) => ({ ...e })) : [],
})
const signalMode = ref<"close" | "cutoff">(source && source.signal_time !== "close" ? "cutoff" : "close")
const cutoff = ref(source && source.signal_time !== "close" ? source.signal_time : "14:50")
const triggerParams = ref<StrategyTriggerParams>({
  days: "weekdays",
  ...(source?.trigger_params ?? defaults.trigger_params ?? {}),
  time: source?.trigger_params?.time ?? proposedTime(source?.signal_time ?? "close"),
})
const emailConfig = ref(source?.alert_params?.email_config ?? "")
const recipientsText = ref(
  [source?.alert_params?.email_to ?? []].flat().join("\n"),
)

const signalTime = computed(() => (signalMode.value === "close" ? "close" : cutoff.value))
const preset = computed(() => props.meta.presets.find((p) => p.key === form.preset) ?? null)
const presetOpen = ref(false)

function choosePreset(key: string) {
  form.preset = key
  presetOpen.value = false
}

function onPresetEscape(event: KeyboardEvent) {
  if (!presetOpen.value) return
  event.stopPropagation()
  presetOpen.value = false
}

function onPresetFocusOut(event: FocusEvent) {
  if (!(event.currentTarget as HTMLElement).contains(event.relatedTarget as Node | null)) presetOpen.value = false
}
const foreignGroup = computed(() =>
  source && source.pool_kind === "group" && (!source.group_owned || source.group_missing)
    ? { id: source.group_id, name: source.group_name, missing: source.group_missing }
    : null,
)
const emailSelected = computed(() => form.channels.includes("email"))

// Propose a schedule time whenever the signal time changes (the operator can still edit it).
watch(signalTime, (signal, previous) => {
  if (signal !== previous) triggerParams.value = { ...triggerParams.value, time: proposedTime(signal) }
})

function toggleChannel(name: string, on: boolean): void {
  form.channels = on ? [...new Set([...form.channels, name])] : form.channels.filter((c) => c !== name)
}

function submit(): void {
  const recipients = recipientsText.value
    .split(/[\s,;]+/)
    .map((r) => r.trim())
    .filter(Boolean)
  const alertParams: StrategyDefinition["alert_params"] = {}
  if (emailConfig.value) alertParams.email_config = emailConfig.value
  if (recipients.length) alertParams.email_to = recipients
  const time = String(triggerParams.value.time ?? "")
  emit("save", {
    name: form.name.trim(),
    preset: form.preset,
    pool_kind: pool.value.kind,
    group_id: pool.value.kind === "group" ? pool.value.groupId : null,
    pool_codes: pool.value.kind === "list" ? pool.value.codes : [],
    start_date: form.start_date,
    initial_capital: Number(form.initial_capital),
    commission_rate: Number(form.commission_rate),
    min_commission: Number(form.min_commission),
    slippage_rate: Number(form.slippage_rate),
    lot_size: Number(form.lot_size),
    fill_price: form.fill_price,
    signal_time: signalTime.value,
    trigger_kind: "fixed_time",
    // `<input type="time">` drops ":00" seconds; the backend accepts both forms.
    trigger_params: { ...triggerParams.value, time: time.length === 5 ? `${time}:00` : time },
    alert_enabled: form.alert_enabled,
    alert_mode: form.alert_mode,
    channels: [...form.channels],
    alert_params: alertParams,
    enabled: form.enabled,
  })
}
</script>

<template>
  <div
    class="fixed inset-0 z-40 flex items-start justify-center overflow-y-auto bg-black/40 p-4 sm:items-center"
    role="dialog"
    aria-modal="true"
    @click.self="emit('close')"
  >
    <form class="w-full max-w-3xl rounded-lg bg-white shadow-xl" @submit.prevent="submit">
      <header class="flex items-center justify-between border-b border-gray-100 px-5 py-3">
        <h3 class="text-base font-medium text-gray-900">{{ initial ? `编辑策略 · ${initial.name}` : "新建策略" }}</h3>
        <button type="button" class="text-gray-400 hover:text-gray-600" aria-label="关闭" @click="emit('close')">✕</button>
      </header>

      <div class="max-h-[75vh] space-y-5 overflow-y-auto px-5 py-4 text-sm">
        <p class="rounded bg-amber-50 px-3 py-2 text-xs text-amber-800">
          修改预设、标的池、资金、费用、整手、成交价、起始日或信号时间会清空已保存的模拟账户，下次运行从起始日重新回放；
          所用分组的成员变化不会清空（移出但仍持有的标的按规则卖出）。模拟盘按前复权价格计算
          （股数为复权口径，分红视为再投资，除权后历史股数/现金可能小幅变化），非实际账户持仓。
        </p>

        <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
          <label class="block">
            <span class="text-gray-700">名称</span>
            <input v-model="form.name" required maxlength="255" class="mt-1 w-full rounded border border-gray-300 px-3 py-2" />
          </label>
          <div class="block">
            <span class="text-gray-700">预设</span>
            <div class="relative mt-1" @focusout="onPresetFocusOut" @keydown.escape="onPresetEscape">
              <button
                type="button"
                class="flex w-full items-center justify-between gap-2 rounded border border-gray-300 bg-white px-3 py-2 text-left"
                @click="presetOpen = !presetOpen"
              >
                <span class="truncate">
                  {{ preset?.label ?? form.preset }}
                  <span class="ml-1 text-xs text-gray-400">{{ form.preset }}</span>
                </span>
                <span class="text-gray-400">▾</span>
              </button>
              <ul
                v-if="presetOpen"
                class="absolute z-10 mt-1 max-h-64 w-full overflow-y-auto rounded border border-gray-200 bg-white py-1 shadow-lg"
              >
                <li v-for="p in meta.presets" :key="p.key">
                  <button
                    type="button"
                    class="block w-full px-3 py-1.5 text-left"
                    :class="p.key === form.preset ? 'bg-blue-50 text-blue-700' : 'hover:bg-gray-100'"
                    @click="choosePreset(p.key)"
                  >
                    {{ p.label }}
                    <span class="ml-1 text-xs text-gray-400">{{ p.key }}</span>
                  </button>
                </li>
              </ul>
            </div>
            <span v-if="preset" class="mt-1 block text-xs text-gray-500">{{ preset.help }}（持仓 {{ preset.top_k }} 只）</span>
          </div>
        </div>

        <fieldset class="rounded border border-gray-200 p-3">
          <legend class="px-1 text-gray-700">标的池</legend>
          <StrategyPoolEditor
            v-model="pool"
            :groups="groups"
            :preset-pool="preset?.pool ?? []"
            :foreign-group="foreignGroup"
          />
        </fieldset>

        <div class="grid grid-cols-2 gap-4 md:grid-cols-3">
          <label class="block">
            <span class="text-gray-700">起始日</span>
            <input v-model="form.start_date" type="date" required class="mt-1 w-full rounded border border-gray-300 px-3 py-2" />
          </label>
          <label class="block">
            <span class="text-gray-700">初始资金</span>
            <input v-model.number="form.initial_capital" type="number" min="1" step="any" class="mt-1 w-full rounded border border-gray-300 px-3 py-2" />
          </label>
          <label class="block">
            <span class="text-gray-700">整手股数</span>
            <input v-model.number="form.lot_size" type="number" min="1" step="1" class="mt-1 w-full rounded border border-gray-300 px-3 py-2" />
          </label>
          <label class="block">
            <span class="text-gray-700">佣金率</span>
            <input v-model.number="form.commission_rate" type="number" min="0" step="any" class="mt-1 w-full rounded border border-gray-300 px-3 py-2" />
          </label>
          <label class="block">
            <span class="text-gray-700">最低佣金</span>
            <input v-model.number="form.min_commission" type="number" min="0" step="any" class="mt-1 w-full rounded border border-gray-300 px-3 py-2" />
          </label>
          <label class="block">
            <span class="text-gray-700">滑点率</span>
            <input v-model.number="form.slippage_rate" type="number" min="0" step="any" class="mt-1 w-full rounded border border-gray-300 px-3 py-2" />
          </label>
        </div>

        <fieldset class="rounded border border-gray-200 p-3">
          <legend class="px-1 text-gray-700">信号与调度</legend>
          <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
            <div class="space-y-2">
              <label class="flex items-center gap-1">
                <input v-model="signalMode" type="radio" value="close" /> 收盘信号
              </label>
              <label class="flex items-center gap-1">
                <input v-model="signalMode" type="radio" value="cutoff" /> 盘中信号
                <input
                  v-model="cutoff"
                  type="time"
                  min="09:31"
                  max="14:59"
                  :disabled="signalMode !== 'cutoff'"
                  class="ml-2 rounded border border-gray-300 px-2 py-1 disabled:bg-gray-50"
                />
              </label>
              <label class="block">
                <span class="text-gray-700">成交价</span>
                <select
                  v-model="form.fill_price"
                  :disabled="signalMode === 'cutoff'"
                  class="mt-1 w-full rounded border border-gray-300 px-3 py-2 disabled:bg-gray-50 disabled:text-gray-400"
                >
                  <option value="close">次日收盘价</option>
                  <option value="open">次日开盘价</option>
                </select>
              </label>
              <p v-if="signalMode === 'cutoff'" class="text-xs text-gray-500">
                盘中信号：当天用截至 {{ cutoff }} 的 1 分钟数据合成当日K线并按该价成交；历史各日按官方日线收盘回放，
                因此当天的信号/成交可能与次日回放不同。
              </p>
              <p v-else class="text-xs text-gray-500">收盘信号：收盘后计算，次日按所选价格成交（订单为预估）。</p>
            </div>
            <div>
              <TriggerParamsEditor v-model="triggerParams" trigger-kind="fixed_time" frequency="1d" with-seconds />
              <p class="mt-1 text-xs text-gray-400">
                {{ signalMode === "cutoff" ? "需在截止时间后 5 分钟内、15:00 前运行" : "需在 15:00 之后运行" }}（北京时间）
              </p>
            </div>
          </div>
        </fieldset>

        <fieldset class="rounded border border-gray-200 p-3">
          <legend class="px-1 text-gray-700">告警</legend>
          <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
            <label class="flex items-center gap-2">
              <input v-model="form.alert_enabled" type="checkbox" /> 发送告警
            </label>
            <label class="block">
              <span class="text-gray-700">告警方式</span>
              <select v-model="form.alert_mode" class="mt-1 w-full rounded border border-gray-300 px-3 py-2">
                <option value="every">每次运行</option>
                <option value="on_orders">仅有订单时</option>
              </select>
            </label>
            <div class="md:col-span-2">
              <span class="text-gray-700">通知渠道</span>
              <div class="mt-1 flex flex-wrap gap-3">
                <label v-for="c in meta.channels" :key="c" class="flex items-center gap-1">
                  <input type="checkbox" :checked="form.channels.includes(c)" @change="toggleChannel(c, ($event.target as HTMLInputElement).checked)" />
                  {{ c }}
                </label>
              </div>
            </div>
            <template v-if="emailSelected">
              <label class="block">
                <span class="text-gray-700">邮件配置</span>
                <select v-model="emailConfig" class="mt-1 w-full rounded border border-gray-300 px-3 py-2">
                  <option value="">默认配置</option>
                  <option v-for="c in emailConfigs" :key="c.id" :value="c.name">{{ c.name }}{{ c.is_default ? "（默认）" : "" }}</option>
                </select>
              </label>
              <label class="block">
                <span class="text-gray-700">收件人覆盖（可选，每行一个）</span>
                <textarea v-model="recipientsText" rows="2" class="mt-1 w-full rounded border border-gray-300 px-3 py-2" placeholder="留空则使用配置中的收件人" />
              </label>
            </template>
          </div>
        </fieldset>

        <label class="flex items-center gap-2">
          <input v-model="form.enabled" type="checkbox" /> 启用定时运行（停用后仍可手动运行）
        </label>
      </div>

      <footer class="flex items-center gap-3 border-t border-gray-100 px-5 py-3">
        <p v-if="serverError" class="mr-auto rounded bg-red-50 px-3 py-1.5 text-sm text-red-700">{{ serverError }}</p>
        <span v-else class="mr-auto" />
        <button type="button" class="rounded border border-gray-300 px-4 py-2 text-sm text-gray-600" @click="emit('close')">取消</button>
        <button type="submit" class="rounded bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50" :disabled="saving">
          {{ saving ? "保存中…" : "保存" }}
        </button>
      </footer>
    </form>
  </div>
</template>
