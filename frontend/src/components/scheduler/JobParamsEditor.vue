<script setup lang="ts">
import type { JobParamField } from "../../api/scheduledJobs"

// Renders a structured input per declared job param so operators never hand-type
// JSON. The model is the assembled `params` object sent verbatim to the API.
const props = defineProps<{ fields: JobParamField[] }>()
const model = defineModel<Record<string, unknown>>({ required: true })

function setValue(name: string, value: unknown): void {
  model.value = { ...model.value, [name]: value }
}

/** A blank/empty value drops the key so the backend falls back to its default. */
function clearIfEmpty(name: string, raw: string): void {
  if (raw.trim() === "") {
    const next = { ...model.value }
    delete next[name]
    model.value = next
  }
}

function asString(name: string): string {
  const v = model.value[name]
  return v === undefined || v === null ? "" : String(v)
}

function asNumber(name: string): number | "" {
  const v = model.value[name]
  return typeof v === "number" ? v : ""
}

function asBool(name: string): boolean {
  return model.value[name] === true
}

function pairPart(name: string, index: 0 | 1): number | "" {
  const v = model.value[name]
  if (Array.isArray(v) && typeof v[index] === "number") return v[index] as number
  return ""
}

function setPairPart(name: string, index: 0 | 1, raw: string): void {
  const current = model.value[name]
  const pair: [number, number] = Array.isArray(current)
    ? [Number(current[0]) || 0, Number(current[1]) || 0]
    : [0, 0]
  pair[index] = raw.trim() === "" ? 0 : Math.trunc(Number(raw))
  setValue(name, pair)
}

/** Parse a numeric input, truncating to an integer for `int`-typed fields. */
function parseNumber(raw: string, type: string): number {
  const n = Number(raw)
  return type === "int" ? Math.trunc(n) : n
}
</script>

<template>
  <div v-if="props.fields.length === 0" class="text-xs text-gray-400">该任务无可配置参数</div>
  <div v-else class="grid grid-cols-1 gap-3 sm:grid-cols-2">
    <label v-for="field in props.fields" :key="field.name" class="block text-sm">
      <span class="text-gray-700">
        {{ field.label }}
        <span v-if="field.required" class="text-red-500">*</span>
      </span>

      <!-- enum -->
      <select
        v-if="field.type === 'enum'"
        :value="asString(field.name)"
        class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
        @change="setValue(field.name, ($event.target as HTMLSelectElement).value || undefined)"
      >
        <option value="">{{ field.required ? "请选择" : "（不限）" }}</option>
        <option v-for="opt in field.options" :key="opt.value" :value="opt.value">
          {{ opt.label }}
        </option>
        <!-- A stored value meta no longer offers (e.g. a restricted agent preset, hidden from non-admins) still shows. -->
        <option
          v-if="asString(field.name) && !field.options?.some((o) => o.value === asString(field.name))"
          :value="asString(field.name)"
          disabled
        >
          {{ asString(field.name) }}（当前值）
        </option>
      </select>

      <!-- bool -->
      <span v-else-if="field.type === 'bool'" class="mt-1 flex items-center gap-2">
        <input
          type="checkbox"
          :checked="asBool(field.name)"
          @change="setValue(field.name, ($event.target as HTMLInputElement).checked)"
        />
        <span class="text-xs text-gray-500">{{ asBool(field.name) ? "开" : "关" }}</span>
      </span>

      <!-- int_pair -->
      <span v-else-if="field.type === 'int_pair'" class="mt-1 flex items-center gap-2">
        <input
          type="number"
          :value="pairPart(field.name, 0)"
          class="w-full rounded border border-gray-300 px-3 py-2 text-sm"
          @input="setPairPart(field.name, 0, ($event.target as HTMLInputElement).value)"
        />
        <span class="text-gray-400">~</span>
        <input
          type="number"
          :value="pairPart(field.name, 1)"
          class="w-full rounded border border-gray-300 px-3 py-2 text-sm"
          @input="setPairPart(field.name, 1, ($event.target as HTMLInputElement).value)"
        />
      </span>

      <!-- int / float -->
      <input
        v-else-if="field.type === 'int' || field.type === 'float'"
        type="number"
        :step="field.type === 'int' ? '1' : 'any'"
        :value="asNumber(field.name)"
        :placeholder="field.placeholder"
        class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
        @input="
          ($event.target as HTMLInputElement).value.trim() === ''
            ? clearIfEmpty(field.name, '')
            : setValue(field.name, parseNumber(($event.target as HTMLInputElement).value, field.type))
        "
      />

      <!-- string -->
      <input
        v-else
        type="text"
        :value="asString(field.name)"
        :placeholder="field.placeholder"
        class="mt-1 w-full rounded border border-gray-300 px-3 py-2 text-sm"
        @input="setValue(field.name, ($event.target as HTMLInputElement).value)"
        @blur="clearIfEmpty(field.name, ($event.target as HTMLInputElement).value)"
      />

      <span v-if="field.help" class="mt-1 block text-xs text-gray-400">{{ field.help }}</span>
    </label>
  </div>
</template>
