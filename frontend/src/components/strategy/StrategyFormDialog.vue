<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue"
import type { EmailConfig } from "../../api/emailConfigs"
import type { Strategy, StrategyDefinition, StrategyMeta, StrategyTriggerParams } from "../../api/strategies"
import type { StrategyPool } from "../../api/strategyPools"
import { groupPresets, normalizeCategory } from "../../utils/strategyFilter"
import TriggerParamsEditor from "../scheduler/TriggerParamsEditor.vue"
import StrategyPoolEditor, { type PoolValue } from "./StrategyPoolEditor.vue"

// Create/edit form for a whole strategy definition. Saving is the parent's job (it shows the
// server's field message back through `serverError`).
const props = defineProps<{
  meta: StrategyMeta
  pools: StrategyPool[]
  emailConfigs: EmailConfig[]
  initial?: Strategy | null
  /** Categories already in use, offered as one-click choices. */
  existingCategories?: string[]
  saving?: boolean
  serverError?: string
}>()
const emit = defineEmits<{ save: [definition: StrategyDefinition]; close: []; refreshPools: [] }>()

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
  // A stored value is already normalised, so it round-trips unchanged when only other fields change.
  category: source?.category ?? "",
  preset: source?.preset ?? props.meta.presets[0]?.key ?? "",
  start_date: source?.start_date ?? defaultStart(),
  initial_capital: source?.initial_capital ?? 100_000,
  commission_rate: source?.commission_rate ?? defaults.commission_rate ?? 0.000085,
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
  poolId: source?.pool_id ?? null,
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
const normalizedCategory = computed(() => normalizeCategory(form.category))
// Code points, as the server counts (a UTF-16 `maxlength` would refuse 33 valid 😀).
const categoryTooLong = computed(() => [...(normalizedCategory.value ?? "")].length > 64)

// The preset dropdown: `presetRoot` (trigger + panel) is its only interaction boundary (design D8).
const presetOpen = ref(false)
const presetQuery = ref("")
const presetFamilyPick = ref("")
const presetRoot = ref<HTMLElement | null>(null)
const presetTrigger = ref<HTMLButtonElement | null>(null)
const presetSearch = ref<HTMLInputElement | null>(null)
const presetGroups = computed(() =>
  groupPresets(props.meta.presets, props.meta.preset_families, presetQuery.value, presetFamilyPick.value),
)

function closePresetAndRefocus(): void {
  presetOpen.value = false
  void nextTick(() => presetTrigger.value?.focus())
}

function choosePreset(key: string): void {
  form.preset = key
  closePresetAndRefocus()
}

// Document-level and in the capture phase: a click on a non-focusable part of the panel drops
// focus to <body>, after which no event would reach handlers on the root itself.
function onDocumentPointerDown(event: PointerEvent): void {
  if (!presetRoot.value?.contains(event.target as Node)) presetOpen.value = false
}

function onDocumentFocusIn(event: FocusEvent): void {
  if (!presetRoot.value?.contains(event.target as Node)) presetOpen.value = false
}

function onDocumentKeyDown(event: KeyboardEvent): void {
  if (event.key !== "Escape" || event.isComposing) return
  // Consumed by the open dropdown: closes only it, never the dialog or the page.
  event.preventDefault()
  event.stopPropagation()
  closePresetAndRefocus()
}

const presetListeners = [
  ["pointerdown", onDocumentPointerDown],
  ["focusin", onDocumentFocusIn],
  ["keydown", onDocumentKeyDown],
] as const

function setPresetListeners(on: boolean): void {
  for (const [type, listener] of presetListeners) {
    if (on) document.addEventListener(type, listener as EventListener, true)
    else document.removeEventListener(type, listener as EventListener, true)
  }
}

watch(presetOpen, (open) => {
  setPresetListeners(open)
  if (open) {
    presetQuery.value = ""
    presetFamilyPick.value = ""
    void nextTick(() => presetSearch.value?.focus())
  }
})
onBeforeUnmount(() => setPresetListeners(false))

// Escape closes the form, after any inner layer had its turn: the preset dropdown consumes its own
// Escape (stopPropagation, before it bubbles to the window). A held key (repeat: the dropdown took the
// first press), a modified Escape, an IME composition or a save in flight keeps the form open. The
// consumed key is marked (preventDefault) so a dialog underneath never acts on it too.
function onWindowKeyDown(event: KeyboardEvent): void {
  if (event.key !== "Escape" || event.defaultPrevented) return
  if (event.repeat || event.isComposing || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
  if (presetOpen.value || props.saving) return
  event.preventDefault()
  emit("close")
}
onMounted(() => window.addEventListener("keydown", onWindowKeyDown))
onBeforeUnmount(() => window.removeEventListener("keydown", onWindowKeyDown))

function onPresetSearchEnter(event: KeyboardEvent): void {
  // An IME confirming a candidate: leave the key alone (it never submits the form mid-composition).
  if (event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  const first = presetGroups.value[0]?.presets[0]
  if (first) choosePreset(first.key)
}
const emailSelected = computed(() => form.channels.includes("email"))

// Propose a schedule time whenever the signal time changes (the operator can still edit it).
watch(signalTime, (signal, previous) => {
  if (signal !== previous) triggerParams.value = { ...triggerParams.value, time: proposedTime(signal) }
})

function toggleChannel(name: string, on: boolean): void {
  form.channels = on ? [...new Set([...form.channels, name])] : form.channels.filter((c) => c !== name)
}

function submit(): void {
  if (categoryTooLong.value) return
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
    category: normalizedCategory.value,
    preset: form.preset,
    pool_kind: pool.value.kind,
    pool_id: pool.value.kind === "pool" ? pool.value.poolId : null,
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
    class="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/40 p-4 sm:items-center"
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
          修改名称、分类、告警或调度不会清空；
          所用标的池的成员变化不会清空（移出但仍持有的标的按规则卖出）。模拟盘按前复权价格计算
          （股数为复权口径，分红视为再投资，除权后历史股数/现金可能小幅变化），非实际账户持仓。
        </p>

        <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
          <label class="block">
            <span class="text-gray-700">名称</span>
            <input v-model="form.name" required maxlength="255" class="mt-1 w-full rounded border border-gray-300 px-3 py-2" />
          </label>
          <div class="block">
            <label class="block">
              <span class="text-gray-700">分类</span>
              <input
                v-model="form.category"
                placeholder="可选，例如：实盘跟踪 / 观察对比"
                class="mt-1 w-full rounded border px-3 py-2"
                :class="categoryTooLong ? 'border-red-400' : 'border-gray-300'"
              />
            </label>
            <span v-if="categoryTooLong" class="mt-1 block text-xs text-red-600">分类最多 64 个字符</span>
            <div v-if="existingCategories?.length" class="mt-1 flex flex-wrap gap-1">
              <button
                v-for="c in existingCategories"
                :key="c"
                type="button"
                class="rounded px-1.5 text-xs"
                :class="c === normalizedCategory ? 'bg-indigo-600 text-white' : 'bg-indigo-50 text-indigo-700 hover:bg-indigo-100'"
                @click="form.category = c"
              >
                {{ c }}
              </button>
            </div>
          </div>
          <div class="block md:col-span-2">
            <span class="text-gray-700">预设</span>
            <div ref="presetRoot" class="relative mt-1">
              <button
                ref="presetTrigger"
                type="button"
                class="flex w-full items-center justify-between gap-2 rounded border border-gray-300 bg-white px-3 py-2 text-left"
                :aria-expanded="presetOpen"
                @click="presetOpen = !presetOpen"
              >
                <span class="truncate">
                  {{ preset?.label ?? form.preset }}
                  <span class="ml-1 text-xs text-gray-400">{{ form.preset }}</span>
                  <span v-if="preset?.family_label" class="ml-1 text-xs text-gray-400">· {{ preset.family_label }}</span>
                </span>
                <span class="text-gray-400">▾</span>
              </button>
              <div v-if="presetOpen" class="absolute z-10 mt-1 w-full rounded border border-gray-200 bg-white shadow-lg">
                <div class="space-y-2 border-b border-gray-100 p-2">
                  <input
                    ref="presetSearch"
                    v-model="presetQuery"
                    type="search"
                    placeholder="搜索预设名称 / key / 规则说明…"
                    class="w-full rounded border border-gray-300 px-2 py-1"
                    @keydown.enter="onPresetSearchEnter"
                  />
                  <div class="flex flex-wrap gap-1 text-xs">
                    <button
                      v-for="f in [{ key: '', label: '全部' }, ...meta.preset_families]"
                      :key="f.key"
                      type="button"
                      class="rounded px-2 py-0.5"
                      :class="presetFamilyPick === f.key ? 'bg-blue-600 text-white' : 'bg-gray-100 text-gray-700 hover:bg-gray-200'"
                      @click="presetFamilyPick = f.key"
                    >
                      {{ f.label }}
                    </button>
                  </div>
                </div>
                <div class="max-h-64 overflow-y-auto py-1">
                  <section v-for="g in presetGroups" :key="g.key">
                    <p class="px-3 pt-2 text-xs text-gray-400">{{ g.label }}</p>
                    <ul>
                      <li v-for="p in g.presets" :key="p.key">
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
                  </section>
                  <p v-if="!presetGroups.length" class="px-3 py-2 text-xs text-gray-500">没有匹配的预设</p>
                </div>
              </div>
            </div>
            <span v-if="preset" class="mt-1 block text-xs text-gray-500">{{ preset.help }}（持仓 {{ preset.top_k }} 只）</span>
          </div>
        </div>

        <fieldset class="rounded border border-gray-200 p-3">
          <legend class="px-1 text-gray-700">标的池</legend>
          <StrategyPoolEditor
            v-model="pool"
            :pools="pools"
            :preset-pool="preset?.pool ?? []"
            :missing-pool-id="source?.pool_missing ? source.pool_id : null"
            @refresh="emit('refreshPools')"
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
        <button type="submit" class="rounded bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:cursor-not-allowed disabled:opacity-50" :disabled="saving || categoryTooLong">
          {{ saving ? "保存中…" : "保存" }}
        </button>
      </footer>
    </form>
  </div>
</template>
