<script setup lang="ts">
import { onMounted, ref } from "vue"
import { listInstruments, type Instrument } from "../api/instruments"
import { classifyFutures, classifyLabel, classifyColor } from "../utils/futures"

const instruments = ref<Instrument[]>([])
const loading = ref(false)
const error = ref("")
const filter = ref<"all" | "main" | "index" | "continuous">("all")

const filtered = ref<Instrument[]>([])

function applyFilter() {
  if (filter.value === "all") {
    filtered.value = instruments.value
  } else {
    filtered.value = instruments.value.filter((i) => classifyFutures(i.code) === filter.value)
  }
}

async function load() {
  loading.value = true
  error.value = ""
  try {
    instruments.value = await listInstruments("futures")
    applyFilter()
  } catch {
    error.value = "加载期货列表失败"
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div>
    <div class="flex items-center justify-between gap-3">
      <h1 class="text-lg font-bold text-gray-900">期货</h1>
      <div class="flex items-center gap-2 text-sm">
        <button
          v-for="opt in ([
            { value: 'all', label: '全部' },
            { value: 'main', label: '主力合约' },
            { value: 'index', label: '期货指数' },
            { value: 'continuous', label: '主力连续' },
          ] as const)"
          :key="opt.value"
          type="button"
          @click="filter = opt.value; applyFilter()"
          :class="[
            'rounded-md px-2.5 py-1 text-xs font-medium transition',
            filter === opt.value
              ? 'bg-blue-600 text-white'
              : 'bg-gray-100 text-gray-600 hover:bg-gray-200',
          ]"
        >
          {{ opt.label }}
        </button>
      </div>
    </div>

    <p v-if="error" class="mt-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ error }}
    </p>

    <section class="mt-4 overflow-x-auto rounded-xl border border-gray-200 bg-white shadow-sm">
      <table v-if="filtered.length" class="w-full text-left text-sm">
        <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500">
          <tr>
            <th class="px-4 py-3 font-medium">代码</th>
            <th class="px-4 py-3 font-medium">名称</th>
            <th class="px-4 py-3 font-medium">分类</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="inst in filtered" :key="inst.id" class="border-b border-gray-100">
            <td class="px-4 py-2 font-mono text-gray-900">{{ inst.code }}</td>
            <td class="px-4 py-2 text-gray-700">{{ inst.name }}</td>
            <td class="px-4 py-2">
              <span
                class="inline-block rounded-full px-2 py-0.5 text-xs font-medium"
                :class="classifyColor(classifyLabel(inst.code))"
              >
                {{ classifyLabel(inst.code) }}
              </span>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="loading" class="px-4 py-10 text-center text-sm text-gray-400">
        加载中...
      </p>
      <p v-else class="px-4 py-10 text-center text-sm text-gray-400">
        暂无期货数据，请前往 系统管理 → 期货同步 获取。
      </p>
    </section>
  </div>
</template>
