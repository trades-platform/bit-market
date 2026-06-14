<script setup lang="ts">
import { onMounted, ref } from "vue"
import { listInstruments, type Instrument } from "../api/instruments"
import { syncFutures, type SyncResult } from "../api/futures"
import { classifyLabel, classifyColor } from "../utils/futures"

const instruments = ref<Instrument[]>([])
const syncing = ref(false)
const error = ref("")
const lastResult = ref<SyncResult | null>(null)

async function load() {
  try {
    instruments.value = await listInstruments("futures")
  } catch {
    error.value = "加载期货列表失败"
  }
}

async function doSync() {
  syncing.value = true
  error.value = ""
  try {
    lastResult.value = await syncFutures()
    await load()
  } catch (e: unknown) {
    const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
    error.value = detail || "同步失败"
  } finally {
    syncing.value = false
  }
}

onMounted(load)
</script>

<template>
  <div>
    <div class="flex items-center gap-3">
      <button
        type="button"
        :disabled="syncing"
        @click="doSync"
        class="inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-gray-300"
      >
        <svg v-if="syncing" class="h-4 w-4 animate-spin" fill="none" viewBox="0 0 24 24">
          <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
          <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v4a4 4 0 00-4 4H4z" />
        </svg>
        {{ syncing ? "同步中..." : "同步期货数据" }}
      </button>

      <span v-if="lastResult" class="text-sm text-gray-500">
        新增 <strong class="text-gray-900">{{ lastResult.added }}</strong>
        · 保留 <strong class="text-gray-900">{{ lastResult.kept }}</strong>
        · 移除 <strong class="text-gray-900">{{ lastResult.removed }}</strong>
        · 迁移分组 <strong class="text-gray-900">{{ lastResult.migrated }}</strong>
        · 共 <strong class="text-gray-900">{{ lastResult.total }}</strong> 只
      </span>
    </div>

    <p v-if="error" class="mt-3 rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ error }}
    </p>

    <section class="mt-4 overflow-x-auto rounded-xl border border-gray-200 bg-white shadow-sm">
      <table v-if="instruments.length" class="w-full text-left text-sm">
        <thead class="border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500">
          <tr>
            <th class="px-4 py-3 font-medium">代码</th>
            <th class="px-4 py-3 font-medium">名称</th>
            <th class="px-4 py-3 font-medium">分类</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="inst in instruments" :key="inst.id" class="border-b border-gray-100">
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
      <p v-else class="px-4 py-10 text-center text-sm text-gray-400">
        点击「同步期货数据」从南华获取合约列表。
      </p>
    </section>
  </div>
</template>
