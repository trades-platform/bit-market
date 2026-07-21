<script setup lang="ts">
import { computed, ref, watch } from "vue"
import type { Group } from "../../api/groups"

const props = withDefaults(
  defineProps<{
    /** Candidate groups (already narrowed to the chosen instrument type). */
    groups: Group[]
    /** Selected group id, or "" when none is chosen. */
    modelValue: number | ""
    disabled?: boolean
    placeholder?: string
  }>(),
  { disabled: false, placeholder: "搜索分组…" },
)

const emit = defineEmits<{ (e: "update:modelValue", value: number | ""): void }>()

const query = ref("")
const open = ref(false)
const active = ref(false) // true while the input is focused / being typed in

const selectedName = computed(
  () => props.groups.find((g) => g.id === props.modelValue)?.name ?? "",
)

// Keep the input text in sync with the external selection while the user is not
// actively editing it (e.g. when editing a job preselects a group).
watch(
  [() => props.modelValue, () => props.groups],
  () => {
    if (!active.value) query.value = selectedName.value
  },
  { immediate: true },
)

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase()
  // An untouched field (query equals the current selection) lists everything.
  if (!q || q === selectedName.value.toLowerCase()) return props.groups
  return props.groups.filter((g) => g.name.toLowerCase().includes(q))
})

function onFocus(ev: FocusEvent): void {
  if (props.disabled) return
  active.value = true
  open.value = true
  ;(ev.target as HTMLInputElement).select()
}

function onInput(ev: Event): void {
  query.value = (ev.target as HTMLInputElement).value
  open.value = true
}

function select(group: Group): void {
  emit("update:modelValue", group.id)
  query.value = group.name
  open.value = false
  active.value = false
}

function clear(): void {
  emit("update:modelValue", "")
  query.value = ""
  open.value = false
}

function onBlur(): void {
  // Delay so a click on an option registers before the list closes.
  window.setTimeout(() => {
    open.value = false
    active.value = false
    query.value = selectedName.value
  }, 120)
}
</script>

<template>
  <div class="relative w-full">
    <div class="flex items-center">
      <input
        :value="query"
        :disabled="disabled"
        :placeholder="disabled ? '先选类型' : placeholder"
        type="text"
        class="w-full rounded border border-gray-300 px-3 py-2 text-sm disabled:bg-gray-50 disabled:text-gray-400"
        @focus="onFocus"
        @input="onInput"
        @blur="onBlur"
        @keydown.esc="open = false"
      />
      <button
        v-if="modelValue !== '' && !disabled"
        type="button"
        class="absolute right-2 text-gray-400 hover:text-gray-600"
        title="清除"
        @mousedown.prevent="clear"
      >
        ×
      </button>
    </div>
    <ul
      v-if="open && filtered.length"
      class="absolute z-20 mt-1 max-h-56 w-full overflow-auto rounded border border-gray-200 bg-white py-1 shadow-lg"
    >
      <li
        v-for="g in filtered"
        :key="g.id"
        :class="[
          'cursor-pointer px-3 py-1.5 text-sm hover:bg-blue-50',
          g.id === modelValue ? 'bg-blue-50 text-blue-700' : 'text-gray-700',
        ]"
        @mousedown.prevent="select(g)"
      >
        {{ g.name }}
      </li>
    </ul>
    <div
      v-else-if="open && !disabled"
      class="absolute z-20 mt-1 w-full rounded border border-gray-200 bg-white px-3 py-2 text-sm text-gray-400 shadow-lg"
    >
      无匹配分组
    </div>
  </div>
</template>
