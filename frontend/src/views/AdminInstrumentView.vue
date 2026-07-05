<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue"
import { AxiosError } from "axios"
import {
  type DeleteIndexResponse,
  type ImportableIndex,
  type ImportIndexResponse,
  type Instrument,
  type InstrumentType,
  createInstrument,
  deleteIndexConstituents,
  deleteInstrument,
  importIndexConstituents,
  importSectorConstituents,
  listImportableIndices,
  listInstrumentPage,
  updateInstrument,
} from "../api/instruments"
import { fetchQuote } from "../api/quote"
import {
  type Group,
  addInstrumentToGroup,
  createGroup,
  deleteGroup,
  listGroups,
  listMemberships,
  removeInstrumentFromGroup,
} from "../api/groups"
import { syncFutures, type SyncResult } from "../api/futures"
import { syncOptions, type OptionSyncResult } from "../api/options"
import { syncHkConnect, type HkConnectSyncResult } from "../api/hkConnect"
import { getSectorBoards, syncSectorInstruments, type SectorSyncResult } from "../api/sectorSync"
import KlineModal from "../components/chart/KlineModal.vue"
import ConstituentDialog from "../components/chart/ConstituentDialog.vue"
import { futuresMarket } from "../utils/futures"

type Market = "cn" | "hk" | "us"

interface TypeConfig {
  type: InstrumentType
  label: string
  market: Market
}

// Supported types for this admin page.
const TYPE_CONFIG: TypeConfig[] = [
  { type: "etf", label: "A股ETF", market: "cn" },
  { type: "cn_stock", label: "A股", market: "cn" },
  { type: "hk_stock", label: "港股", market: "hk" },
  { type: "us_stock", label: "美股", market: "us" },
  { type: "futures", label: "期货", market: "cn" },
  { type: "option", label: "期权", market: "cn" },
  { type: "sector", label: "板块", market: "cn" },
]

const typeByValue = new Map<InstrumentType, TypeConfig>(TYPE_CONFIG.map((c) => [c.type, c]))

function labelOf(type: InstrumentType): string {
  return typeByValue.get(type)?.label ?? type
}

function marketOf(type: InstrumentType): Market | undefined {
  return typeByValue.get(type)?.market
}

// Soft, non-blocking validation. Returns a warning message or "" when the code
// matches the market's expected format.
function validateCode(market: Market | undefined, code: string): string {
  const value = code.trim()
  if (!value) return ""
  switch (market) {
    case "cn":
      return /^\d{6}$/.test(value) ? "" : "A股代码通常为 6 位数字。"
    case "hk":
      return /^\d+$/.test(value) ? "" : "港股代码通常为数字。"
    case "us":
      return /^[A-Za-z.]+$/.test(value) ? "" : "美股代码通常为字母代号。"
    default:
      return ""
  }
}

// 港股 codes are left-padded with zeros to 5 digits (e.g. 700 -> 00700); 美股
// codes are upper-cased (e.g. aapl -> AAPL).
function normalizeCode(type: InstrumentType, code: string): string {
  const value = code.trim()
  if (type === "hk_stock" && /^\d+$/.test(value) && value.length < 5) {
    return value.padStart(5, "0")
  }
  if (type === "us_stock") {
    return value.toUpperCase()
  }
  return value
}

const instruments = ref<Instrument[]>([])
const groups = ref<Group[]>([])
// instrument id -> set of group ids it belongs to
const membership = ref<Map<number, Set<number>>>(new Map())
const loading = ref(false)
const error = ref("")
const totalInstruments = ref(0)
const page = ref(1)
const pageSize = ref(100)
const typeCounts = ref<Map<InstrumentType, number>>(new Map())

// The instrument type (品种) the page is focused on. The add form, group
// management, and list are all scoped to this type.
const activeType = ref<InstrumentType>(TYPE_CONFIG[0].type)

const newCode = ref("")
const newName = ref("")
// Optional existing group to assign the new instrument to on creation ("" = none).
const newGroupId = ref("")
const creating = ref(false)

const newCodeWarning = computed(() => validateCode(marketOf(activeType.value), newCode.value))

// --- Name auto-fill (A 股 ETF / A 股 / 港股 / 美股) ------------------------
// When the code looks complete for its market we resolve its name via
// GET /market/quote and fill it (A 股/ETF served by tencent/tickflow, 港股/美股
// by tencent). We never overwrite a name the user typed themselves; but if the
// name still matches a previous auto-fill and the code changed, we refresh it so
// a corrected code gets the right name instead of a stale one.
const nameCache = new Map<string, string>()
let nameAbort: AbortController | null = null
const nameResolving = ref(false)
const nameNotFound = ref(false)
// (code, name) of the last successful auto-fill, to tell an untouched auto-fill
// (equal) apart from a user-edited name (different) when the code changes.
const lastAutofill = ref<{ code: string; name: string } | null>(null)

function quoteDomainOf(type: InstrumentType): string | null {
  if (type === "etf") return "cn_etf"
  if (type === "cn_stock") return "cn_stock"
  if (type === "hk_stock") return "hk_stock"
  if (type === "us_stock") return "us_stock"
  return null
}

// Decide whether a raw code is complete enough to resolve, and return the
// canonical (quote/store) form. A 股/ETF need exactly 6 digits; 港股 accepts
// 1-5 digits and is zero-padded to 5; 美股 is an alphabetic ticker, upper-cased
// (the forms the quote backend expects).
function resolvableCode(type: InstrumentType, raw: string): string | null {
  const value = raw.trim()
  if (type === "hk_stock") {
    return /^\d{1,5}$/.test(value) ? normalizeCode(type, value) : null
  }
  if (type === "us_stock") {
    return /^[A-Za-z.]+$/.test(value) ? normalizeCode(type, value) : null
  }
  return /^\d{6}$/.test(value) ? value : null
}

async function resolveName(code: string, domain: string) {
  nameAbort?.abort()
  const ac = new AbortController()
  nameAbort = ac
  nameResolving.value = true
  nameNotFound.value = false
  try {
    const { quotes } = await fetchQuote([code], domain, ac.signal)
    if (ac.signal.aborted) return
    const name = quotes[code]?.name?.trim()
    if (!name) {
      nameNotFound.value = true
      return
    }
    nameCache.set(`${domain}:${code}`, name)
    // Re-check after the await: code/type/name may have changed in the meantime.
    if (resolvableCode(activeType.value, newCode.value) !== code) return
    if (quoteDomainOf(activeType.value) !== domain) return
    if (newName.value.trim() !== "") return
    newName.value = name
    lastAutofill.value = { code, name }
  } catch {
    // An abort means a newer request superseded this one — leave UI state to it.
    if (ac.signal.aborted) return
    // Graceful: leave the field empty; the user can type the name manually.
    nameNotFound.value = true
  } finally {
    // Only the active controller owns the resolving flag; a superseded call must
    // not reset it (the newer request is still in flight).
    if (nameAbort === ac) {
      nameAbort = null
      nameResolving.value = false
    }
  }
}

watch([newCode, activeType], () => {
  const domain = quoteDomainOf(activeType.value)
  const code = domain ? resolvableCode(activeType.value, newCode.value) : null
  nameNotFound.value = false
  if (!domain || !code) {
    nameResolving.value = false
    return
  }
  // A name the user authored (and isn't our last auto-fill) is left untouched.
  const current = newName.value.trim()
  if (current !== "" && lastAutofill.value?.name !== current) return
  const cached = nameCache.get(`${domain}:${code}`)
  if (cached !== undefined) {
    newName.value = cached
    lastAutofill.value = { code, name: cached }
    return
  }
  // Empty name, or an untouched auto-fill whose code changed → (re)resolve.
  newName.value = ""
  void resolveName(code, domain)
})

// Groups are type-scoped, so a pending selection becomes invalid when the active
// type changes; clear it so we never assign to a group of the wrong type.
watch(activeType, () => {
  newGroupId.value = ""
})

const editingId = ref<number | null>(null)
const editName = ref("")
const savingEdit = ref(false)

// K-line modal state. Futures route through their nanhua domain; every other
// type relies on core-data's default routing (no explicit market), matching the
// ETF/股票 views.
const klineSymbol = ref("")
const klineName = ref("")
const klineMarket = ref("")
const showKlineModal = ref(false)

function openKline(inst: Instrument) {
  klineSymbol.value = inst.code
  klineName.value = inst.name
  // Futures route via nanhua; sector boards route via tdx (numeric board codes
  // resolve regardless of which sector domain is passed).
  klineMarket.value =
    inst.type === "futures" ? futuresMarket(inst.code)
    : inst.type === "sector" ? "cn_industry"
    : ""
  showKlineModal.value = true
}

// ETF constituents (成分股) dialog, opened from the 代码 column for ETFs.
const showConstituents = ref(false)
const constituentsSymbol = ref("")
const constituentsName = ref("")
function openConstituents(inst: Instrument) {
  constituentsSymbol.value = inst.code
  constituentsName.value = inst.name
  showConstituents.value = true
}

const newGroupName = ref("")
const creatingGroup = ref(false)
let searchReloadTimer: ReturnType<typeof setTimeout> | null = null
const suppressFilterReload = ref(false)
let pageRequestSeq = 0

// Futures-only: sync contracts from the nanhua backend.
const syncing = ref(false)
const syncResult = ref<SyncResult | null>(null)

// hk_stock-only: sync the 港股通 (Stock-Connect) constituents from baidu.
const syncingHk = ref(false)
const hkSyncResult = ref<HkConnectSyncResult | null>(null)

// sector-only: sync 行业/概念/策略/申万 boards from tdx into sector instruments.
const syncingSectors = ref(false)
const sectorSyncResult = ref<SectorSyncResult | null>(null)

// option-only: sync ETF option contracts from the starshine backend.
const syncingOptions = ref(false)
const optionSyncResult = ref<OptionSyncResult | null>(null)

// List filters (品种 is handled by activeType, not a filter).
const searchQuery = ref("")
const groupFilter = ref("all") // "all" | "none" | String(groupId)

// 申万二级 board names — used to hide the auto-generated per-board cn_stock
// groups from the A股 management view (each board import lands as a cn_stock
// group named after the board). Loaded best-effort in loadMeta; empty until the
// sector boards are synced, in which case nothing is hidden (graceful no-op).
const sectorBoardNames = ref<Set<string>>(new Set())

// Groups belonging to the active type (groups are type-scoped). For cn_stock,
// drop the 申万二级 per-board classification groups so they don't drown out the
// user's real groups (持仓, 科创50, …); other types are shown verbatim.
const activeGroups = computed(() => {
  const base = groups.value.filter((g) => g.type === activeType.value)
  if (activeType.value !== "cn_stock") return base
  return base.filter((g) => !sectorBoardNames.value.has(g.name))
})
// Collapsible group list — show the first few chips, expand on click.
const _MAX_GROUP_CHIPS = 8
const groupsExpanded = ref(false)
watch(activeType, () => { groupsExpanded.value = false })
const visibleGroups = computed(() =>
  groupsExpanded.value || activeGroups.value.length <= _MAX_GROUP_CHIPS
    ? activeGroups.value
    : activeGroups.value.slice(0, _MAX_GROUP_CHIPS),
)

const instrumentRows = computed(() =>
  instruments.value.map((inst) => {
    const ids = membership.value.get(inst.id) ?? new Set<number>()
    const groupsForInst = [...ids]
      .map((id) => groupById.value.get(id))
      .filter((group): group is Group => !!group)
    const availableGroups = groups.value.filter((group) => group.type === inst.type && !ids.has(group.id))
    return {
      inst,
      groups: groupsForInst,
      availableGroups,
      hasGroups: groupsForInst.length > 0,
      addKey: `add-${inst.id}-${groupsForInst.map((group) => group.id).join("-")}`,
    }
  }),
)

const totalPages = computed(() => Math.max(1, Math.ceil(totalInstruments.value / pageSize.value)))
const pageStart = computed(() => (totalInstruments.value === 0 ? 0 : (page.value - 1) * pageSize.value + 1))
const pageEnd = computed(() => Math.min(page.value * pageSize.value, totalInstruments.value))
const currentTypeCount = computed(() => typeCounts.value.get(activeType.value) ?? 0)

const isFiltering = computed(
  () => searchQuery.value.trim() !== "" || groupFilter.value !== "all" || page.value > 1,
)

function clearFilters() {
  searchQuery.value = ""
  groupFilter.value = "all"
  page.value = 1
  void loadPage()
}

function goPrevPage(): void {
  if (page.value <= 1) return
  page.value -= 1
  void loadPage()
}

function goNextPage(): void {
  if (page.value >= totalPages.value) return
  page.value += 1
  void loadPage()
}

// Reset transient list state when the user switches the active type.
watch(activeType, () => {
  suppressFilterReload.value = true
  groupFilter.value = "all"
  searchQuery.value = ""
  page.value = 1
  cancelEdit()
  void loadAll().finally(() => {
    suppressFilterReload.value = false
  })
})

watch(groupFilter, () => {
  if (suppressFilterReload.value) return
  page.value = 1
  void loadPage()
})

watch(searchQuery, () => {
  if (suppressFilterReload.value) return
  page.value = 1
  if (searchReloadTimer) {
    clearTimeout(searchReloadTimer)
  }
  searchReloadTimer = setTimeout(() => {
    void loadPage()
  }, 250)
})

function describeError(err: unknown, fallback: string): string {
  if (err instanceof AxiosError) {
    if (err.response?.status === 409) return "已存在同名记录。"
    const detail = err.response?.data?.detail
    if (typeof detail === "string") return detail
  }
  return fallback
}

const groupById = computed(() => {
  const map = new Map<number, Group>()
  for (const g of groups.value) map.set(g.id, g)
  return map
})

async function loadMeta() {
  const [groupList, memberships] = await Promise.all([listGroups(), listMemberships()])
  groups.value = groupList

  // 申万二级 board names are best-effort: a fetch failure (or no sync yet)
  // just leaves the board-group filter as a no-op rather than blocking the
  // group / membership load that drives the rest of the view.
  try {
    const sectorBoards = await getSectorBoards("cn_sw_l2")
    sectorBoardNames.value = new Set(sectorBoards.boards.map((b) => b.name))
  } catch {
    sectorBoardNames.value = new Set()
  }

  // One request for the whole membership map (group_id ↔ instrument_id),
  // instead of a per-group fan-out that floods the server with N requests.
  const map = new Map<number, Set<number>>()
  for (const [gid, instrumentIds] of Object.entries(memberships)) {
    const groupId = Number(gid)
    for (const instrumentId of instrumentIds) {
      if (!map.has(instrumentId)) map.set(instrumentId, new Set())
      map.get(instrumentId)!.add(groupId)
    }
  }
  membership.value = map

  // Reset the group filter if the selected group no longer exists.
  if (
    groupFilter.value !== "all" &&
    groupFilter.value !== "none" &&
    !groupList.some((g) => String(g.id) === groupFilter.value)
  ) {
    suppressFilterReload.value = true
    groupFilter.value = "all"
    suppressFilterReload.value = false
  }
}

async function loadPage() {
  const seq = ++pageRequestSeq
  const response = await listInstrumentPage({
    type: activeType.value,
    q: searchQuery.value.trim() || undefined,
    group_filter: groupFilter.value,
    page: page.value,
    page_size: pageSize.value,
  })
  if (seq != pageRequestSeq) return
  instruments.value = response.items
  totalInstruments.value = response.total
  page.value = response.page
  pageSize.value = response.page_size
  typeCounts.value = new Map(response.type_counts.map((item) => [item.type, item.count]))
}

async function loadAll() {
  loading.value = true
  error.value = ""
  try {
    await loadMeta()
    await loadPage()
  } catch (err) {
    error.value = describeError(err, "加载数据失败。")
  } finally {
    loading.value = false
  }
}

async function handleCreate() {
  const code = normalizeCode(activeType.value, newCode.value)
  const name = newName.value.trim()
  if (!code || !name) {
    error.value = "请填写代码和名称。"
    return
  }
  creating.value = true
  error.value = ""
  try {
    const created = await createInstrument({ type: activeType.value, code, name })
    const groupId = Number(newGroupId.value)
    newCode.value = ""
    newName.value = ""
    newGroupId.value = ""
    // The instrument already exists; surface a group-assignment failure without
    // discarding the successful create, and always refresh the list afterwards.
    if (groupId) {
      try {
        await addInstrumentToGroup(groupId, created.id)
      } catch (err) {
        error.value = describeError(err, "标的已创建，但加入分组失败。")
      }
    }
    await loadAll()
  } catch (err) {
    const groupId = Number(newGroupId.value)
    if (err instanceof AxiosError && err.response?.status === 409 && groupId) {
      // Instrument exists — try to add it to the selected group instead.
      const existing = instruments.value.find(
        (i) => i.type === activeType.value && i.code === code,
      )
      if (existing) {
        try {
          await addInstrumentToGroup(groupId, existing.id)
          newCode.value = ""
          newName.value = ""
          newGroupId.value = ""
          await loadAll()
          return
        } catch (groupErr) {
          error.value = describeError(groupErr, "标的已存在，但加入分组失败。")
          return
        }
      }
    }
    error.value = describeError(err, "创建标的失败。")
  } finally {
    creating.value = false
  }
}

function startEdit(inst: Instrument) {
  editingId.value = inst.id
  editName.value = inst.name
  error.value = ""
}

function cancelEdit() {
  editingId.value = null
  editName.value = ""
}

async function saveEdit(inst: Instrument) {
  const name = editName.value.trim()
  if (!name) {
    error.value = "名称不能为空。"
    return
  }
  savingEdit.value = true
  error.value = ""
  try {
    await updateInstrument(inst.id, { name })
    cancelEdit()
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "更新标的失败。")
  } finally {
    savingEdit.value = false
  }
}

async function handleDelete(inst: Instrument) {
  if (!window.confirm(`确定要删除${labelOf(inst.type)}“${inst.name}”（${inst.code}）吗？`)) return
  error.value = ""
  try {
    await deleteInstrument(inst.id)
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "删除标的失败。")
  }
}

async function handleCreateGroup() {
  const name = newGroupName.value.trim()
  if (!name) {
    error.value = "请输入分组名称。"
    return
  }
  creatingGroup.value = true
  error.value = ""
  try {
    await createGroup(name, activeType.value)
    newGroupName.value = ""
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "创建分组失败。")
  } finally {
    creatingGroup.value = false
  }
}

async function handleDeleteGroup(group: Group) {
  if (!window.confirm(`确定要删除分组“${group.name}”吗？该分组下的标的不会被删除。`)) return
  error.value = ""
  try {
    await deleteGroup(group.id)
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "删除分组失败。")
  }
}

async function handleAssign(inst: Instrument, event: Event) {
  const select = event.target as HTMLSelectElement
  const groupId = Number(select.value)
  if (!groupId) return
  error.value = ""
  try {
    await addInstrumentToGroup(groupId, inst.id)
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "添加到分组失败。")
  }
}

async function handleUnassign(inst: Instrument, group: Group) {
  error.value = ""
  try {
    await removeInstrumentFromGroup(group.id, inst.id)
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "移出分组失败。")
  }
}

async function handleSyncFutures() {
  syncing.value = true
  error.value = ""
  try {
    syncResult.value = await syncFutures()
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "同步期货数据失败。")
  } finally {
    syncing.value = false
  }
}

async function handleSyncOptions() {
  syncingOptions.value = true
  error.value = ""
  try {
    optionSyncResult.value = await syncOptions()
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "同步期权数据失败。")
  } finally {
    syncingOptions.value = false
  }
}

async function handleSyncHkConnect() {
  syncingHk.value = true
  error.value = ""
  try {
    hkSyncResult.value = await syncHkConnect()
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "同步港股通失败。")
  } finally {
    syncingHk.value = false
  }
}

// sector-only: sync 行业/概念/策略/申万 boards from tdx → sector instruments.
async function handleSyncSectors() {
  syncingSectors.value = true
  error.value = ""
  try {
    sectorSyncResult.value = await syncSectorInstruments()
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "同步板块失败。")
  } finally {
    syncingSectors.value = false
  }
}

// cn_stock-only: one-click import of an index's constituents (e.g. 科创50),
// auto-creating a same-named group. Mirrors the futures-sync panel.
const importableIndices = ref<ImportableIndex[]>([])
const selectedImportIndex = ref("")
// Pseudo-option for the 申万二级 sector-constituent bulk import (grouped by board name).
const _SECTOR_SW_L2 = "__sector_sw_l2__"
const importOptions = computed<ImportableIndex[]>(() => [
  { code: _SECTOR_SW_L2, name: "板块（申万二级成分股）" },
  ...importableIndices.value,
])
const importing = ref(false)
const importResult = ref<ImportIndexResponse | null>(null)
const deleting = ref(false)
const deleteResult = ref<DeleteIndexResponse | null>(null)

async function loadImportableIndices() {
  try {
    importableIndices.value = await listImportableIndices()
    if (!selectedImportIndex.value && importableIndices.value.length) {
      selectedImportIndex.value = importableIndices.value[0].code
    }
  } catch {
    // Non-critical: an empty dropdown just disables the import button.
  }
}

async function handleImportIndex() {
  if (!selectedImportIndex.value || importing.value) return
  importing.value = true
  error.value = ""
  try {
    importResult.value =
      selectedImportIndex.value === _SECTOR_SW_L2
        ? await importSectorConstituents()
        : await importIndexConstituents(selectedImportIndex.value)
    deleteResult.value = null
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "导入成分股失败。")
  } finally {
    importing.value = false
  }
}

async function handleDeleteIndex() {
  const index = selectedImportIndex.value
  if (!index || index === _SECTOR_SW_L2 || deleting.value) return
  if (
    !window.confirm(
      `确定撤掉“${index}”吗？将删除该指数分组，以及只属于该分组的成分股（与其它分组共享的会保留）。`,
    )
  )
    return
  deleting.value = true
  error.value = ""
  try {
    deleteResult.value = await deleteIndexConstituents(index)
    importResult.value = null
    await loadAll()
  } catch (err) {
    error.value = describeError(err, "删除成分股失败。")
  } finally {
    deleting.value = false
  }
}

onMounted(() => {
  loadAll()
  loadImportableIndices()
})

onBeforeUnmount(() => {
  if (searchReloadTimer) {
    clearTimeout(searchReloadTimer)
    searchReloadTimer = null
  }
})
</script>

<template>
  <div class="space-y-6">
    <!-- Type (品种) selector -->
    <nav class="flex flex-wrap gap-1.5 rounded-lg border border-gray-200 bg-white p-1.5">
      <button
        v-for="cfg in TYPE_CONFIG"
        :key="cfg.type"
        type="button"
        class="inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium transition-colors"
        :class="activeType === cfg.type ? 'bg-blue-600 text-white' : 'text-gray-600 hover:bg-gray-100'"
        @click="activeType = cfg.type"
      >
        {{ cfg.label }}
        <span
          class="rounded-full px-1.5 text-xs font-medium"
          :class="activeType === cfg.type ? 'bg-blue-500/60 text-white' : 'bg-gray-100 text-gray-500'"
        >
          {{ typeCounts.get(cfg.type) ?? 0 }}
        </span>
      </button>
    </nav>

    <!-- Futures-only: sync contracts from the nanhua backend -->
    <section
      v-if="activeType === 'futures'"
      class="rounded-lg border border-gray-200 bg-white p-4"
    >
      <div class="flex flex-wrap items-center gap-3">
        <button
          type="button"
          :disabled="syncing"
          class="inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-gray-300"
          @click="handleSyncFutures"
        >
          <svg v-if="syncing" class="h-4 w-4 animate-spin" fill="none" viewBox="0 0 24 24">
            <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
            <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v4a4 4 0 00-4 4H4z" />
          </svg>
          {{ syncing ? "同步中..." : "同步期货数据" }}
        </button>
        <span v-if="syncResult" class="text-sm text-gray-500">
          新增 <strong class="text-gray-900">{{ syncResult.added }}</strong>
          · 保留 <strong class="text-gray-900">{{ syncResult.kept }}</strong>
          · 移除 <strong class="text-gray-900">{{ syncResult.removed }}</strong>
          · 迁移分组 <strong class="text-gray-900">{{ syncResult.migrated }}</strong>
          · 共 <strong class="text-gray-900">{{ syncResult.total }}</strong> 只
        </span>
      </div>
      <p class="mt-2 text-xs text-gray-500">
        从南华获取主力、指数、连续合约列表；主力换月时会自动把旧合约的分组迁移到新主力合约。
      </p>
    </section>

    <!-- option-only: sync ETF option contracts from the starshine backend -->
    <section
      v-if="activeType === 'option'"
      class="rounded-lg border border-gray-200 bg-white p-4"
    >
      <div class="flex flex-wrap items-center gap-3">
        <button
          type="button"
          :disabled="syncingOptions"
          class="inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-gray-300"
          @click="handleSyncOptions"
        >
          <svg v-if="syncingOptions" class="h-4 w-4 animate-spin" fill="none" viewBox="0 0 24 24">
            <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
            <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v4a4 4 0 00-4 4H4z" />
          </svg>
          {{ syncingOptions ? "同步中..." : "同步期权数据" }}
        </button>
        <span v-if="optionSyncResult" class="text-sm text-gray-500">
          新增 <strong class="text-gray-900">{{ optionSyncResult.added }}</strong>
          · 保留 <strong class="text-gray-900">{{ optionSyncResult.kept }}</strong>
          · 移除 <strong class="text-gray-900">{{ optionSyncResult.removed }}</strong>
          · 共 <strong class="text-gray-900">{{ optionSyncResult.total }}</strong> 只
        </span>
      </div>
      <p class="mt-2 text-xs text-gray-500">
        从 starshine（AmazingData）获取 ETF 期权合约列表；首次同步需 ~15s 冷启动。期权链在「期权」页面按标的 / 到期月 / 认购认沽 / 行权价展开。
      </p>
    </section>

    <!-- hk_stock-only: sync the 港股通 constituents from the baidu backend -->
    <section
      v-if="activeType === 'hk_stock'"
      class="rounded-lg border border-gray-200 bg-white p-4"
    >
      <div class="flex flex-wrap items-center gap-3">
        <button
          type="button"
          :disabled="syncingHk"
          class="inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-gray-300"
          @click="handleSyncHkConnect"
        >
          <svg v-if="syncingHk" class="h-4 w-4 animate-spin" fill="none" viewBox="0 0 24 24">
            <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
            <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v4a4 4 0 00-4 4H4z" />
          </svg>
          {{ syncingHk ? "同步中..." : "同步港股通" }}
        </button>
        <span v-if="hkSyncResult" class="text-sm text-gray-500">
          新增 <strong class="text-gray-900">{{ hkSyncResult.created }}</strong>
          · 已存在 <strong class="text-gray-900">{{ hkSyncResult.skipped }}</strong>
          · 加入分组 <strong class="text-gray-900">{{ hkSyncResult.linked }}</strong>
          · 共 <strong class="text-gray-900">{{ hkSyncResult.total }}</strong> 只（分组：{{ hkSyncResult.group }}）
        </span>
      </div>
      <p class="mt-2 text-xs text-gray-500">
        从百度获取港股通（沪深港股通）成分股，导入为港股标的并归入「港股通」分组；不会删除你已有的其它港股。
      </p>
    </section>

    <!-- sector-only: sync 行业/概念/策略/申万 板块 from tdx -->
    <section
      v-if="activeType === 'sector'"
      class="rounded-lg border border-gray-200 bg-white p-4"
    >
      <div class="flex flex-wrap items-center gap-3">
        <button
          type="button"
          :disabled="syncingSectors"
          class="inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-gray-300"
          @click="handleSyncSectors"
        >
          <svg v-if="syncingSectors" class="h-4 w-4 animate-spin" fill="none" viewBox="0 0 24 24">
            <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
            <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v4a4 4 0 00-4 4H4z" />
          </svg>
          {{ syncingSectors ? "同步中..." : "同步板块" }}
        </button>
        <span v-if="sectorSyncResult" class="text-sm text-gray-500">
          新增 <strong class="text-gray-900">{{ sectorSyncResult.created }}</strong>
          · 加入分组 <strong class="text-gray-900">{{ sectorSyncResult.linked }}</strong>
          · 共 <strong class="text-gray-900">{{ sectorSyncResult.total }}</strong> 个板块
        </span>
      </div>
      <p class="mt-2 text-xs text-gray-500">
        从 tdx 获取全部六大分类（行业/概念/策略/申万一级/二级/三级）的板块列表，导入为板块标的；每个板块自动归入其分类分组，方便你进一步自定义分组管理。
      </p>
    </section>

    <!-- cn_stock-only: one-click import of an index's constituents -->
    <section
      v-if="activeType === 'cn_stock'"
      class="rounded-lg border border-gray-200 bg-white p-4"
    >
      <div class="flex flex-wrap items-center gap-3">
        <select
          v-model="selectedImportIndex"
          :disabled="importing"
          class="rounded-md border border-gray-300 bg-white px-2.5 py-1.5 text-sm text-gray-900 disabled:bg-gray-100"
        >
          <option v-for="idx in importOptions" :key="idx.code" :value="idx.code">
            {{ idx.name }}
          </option>
        </select>
        <button
          type="button"
          :disabled="importing || !selectedImportIndex"
          class="inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-gray-300"
          @click="handleImportIndex"
        >
          <svg v-if="importing" class="h-4 w-4 animate-spin" fill="none" viewBox="0 0 24 24">
            <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
            <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v4a4 4 0 00-4 4H4z" />
          </svg>
          {{ importing ? "导入中..." : "导入成分股" }}
        </button>
        <span v-if="importResult" class="text-sm text-gray-500">
          新增 <strong class="text-gray-900">{{ importResult.created }}</strong>
          · 已存在 <strong class="text-gray-900">{{ importResult.skipped }}</strong>
          · 共 <strong class="text-gray-900">{{ importResult.total }}</strong> 只<template
            v-if="importResult.group"
          >
            （分组：{{ importResult.group.name }}）</template
          >
        </span>
        <button
          type="button"
          :disabled="deleting || !selectedImportIndex || selectedImportIndex === _SECTOR_SW_L2"
          class="inline-flex items-center gap-1.5 rounded-md border border-red-300 bg-white px-3 py-1.5 text-sm font-medium text-red-600 transition hover:bg-red-50 disabled:cursor-not-allowed disabled:text-gray-400 disabled:hover:bg-white"
          @click="handleDeleteIndex"
        >
          {{ deleting ? "删除中..." : "删除成分股" }}
        </button>
        <span v-if="deleteResult" class="text-sm text-gray-500">
          删除 <strong class="text-gray-900">{{ deleteResult.deleted }}</strong>
          · 保留 <strong class="text-gray-900">{{ deleteResult.kept }}</strong>（共享）
          · 共 <strong class="text-gray-900">{{ deleteResult.total }}</strong> 只
        </span>
      </div>
      <p class="mt-2 text-xs text-gray-500">
        选择指数一键导入其全部成分股为 A 股标的，并以指数名自动创建/复用同名分组；重复导入只会补齐缺失项。
      </p>
    </section>

    <!-- Top row: Add instrument + Group management (scoped to the active type) -->
    <div class="grid gap-4 lg:grid-cols-2">
      <!-- Add instrument card (hidden for sector — boards are synced, not added manually) -->
      <section v-if="activeType !== 'sector'" class="rounded-lg border border-gray-200 bg-white p-4">
        <h3 class="text-sm font-semibold text-gray-700">添加{{ labelOf(activeType) }}</h3>
        <p class="mt-1 text-xs text-gray-500">录入你要跟踪的代码与名称。</p>
        <form class="mt-4 space-y-3" @submit.prevent="handleCreate">
          <div class="grid gap-3 sm:grid-cols-3">
            <div class="flex flex-col">
              <label class="mb-1 text-xs font-medium text-gray-600" for="inst-code">代码</label>
              <input
                id="inst-code"
                v-model="newCode"
                type="text"
                placeholder="如 510300"
                :aria-describedby="newCodeWarning ? 'inst-code-warning' : undefined"
                class="w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
              />
            </div>
            <div class="flex flex-col">
              <label class="mb-1 text-xs font-medium text-gray-600" for="inst-name">名称</label>
              <input
                id="inst-name"
                v-model="newName"
                type="text"
                :placeholder="nameResolving ? '查询中…' : '如 沪深300ETF'"
                class="w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
              />
            </div>
            <div class="flex flex-col">
              <label class="mb-1 text-xs font-medium text-gray-600" for="inst-group">分组（可选）</label>
              <select
                id="inst-group"
                v-model="newGroupId"
                class="w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
              >
                <option value="">不加入分组</option>
                <option v-for="group in activeGroups" :key="group.id" :value="String(group.id)">
                  {{ group.name }}
                </option>
              </select>
              <p v-if="activeGroups.length === 0" class="mt-1 text-xs text-gray-400">
                暂无{{ labelOf(activeType) }}分组，可在右侧「分组」新建。
              </p>
            </div>
          </div>
          <p v-if="newCodeWarning" id="inst-code-warning" class="text-xs text-amber-600">{{ newCodeWarning }}</p>
          <p v-if="nameNotFound" class="text-xs text-gray-400">未查到名称，请手动填写。</p>
          <button
            type="submit"
            :disabled="creating"
            class="w-full rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-blue-700 disabled:opacity-50 sm:w-auto"
          >
            {{ creating ? "添加中..." : "添加标的" }}
          </button>
        </form>
      </section>

      <!-- Group management card -->
      <section class="rounded-lg border border-gray-200 bg-white p-4">
        <h3 class="text-sm font-semibold text-gray-700">{{ labelOf(activeType) }}分组</h3>
        <p class="mt-1 text-xs text-gray-500">分组按品种隔离，只能容纳同品种的标的。</p>
        <div class="mt-4 flex gap-2">
          <input
            id="group-name"
            v-model="newGroupName"
            type="text"
            placeholder="新建分组，如 持仓、科技"
            class="min-w-0 flex-1 rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
            @keyup.enter="handleCreateGroup"
          />
          <button
            type="button"
            :disabled="creatingGroup"
            class="shrink-0 rounded-md bg-gray-800 px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-gray-900 disabled:opacity-50"
            @click="handleCreateGroup"
          >
            {{ creatingGroup ? "创建中..." : "新建" }}
          </button>
        </div>
        <div class="mt-3 flex flex-wrap gap-2">
          <span v-if="activeGroups.length === 0" class="text-sm text-gray-400">还没有分组。</span>
          <span
            v-for="group in visibleGroups"
            :key="group.id"
            class="inline-flex items-center gap-1 rounded-full bg-gray-100 px-3 py-1 text-sm text-gray-700"
          >
            {{ group.name }}
            <button
              type="button"
              class="text-gray-400 hover:text-red-600"
              :title="`删除分组 ${group.name}`"
              @click="handleDeleteGroup(group)"
            >
              ×
            </button>
          </span>
          <button
            v-if="activeGroups.length > _MAX_GROUP_CHIPS"
            type="button"
            class="rounded-full bg-gray-50 px-3 py-1 text-sm text-blue-600 transition hover:bg-gray-100"
            @click="groupsExpanded = !groupsExpanded"
          >
            {{ groupsExpanded ? "收起" : `展开（共 ${activeGroups.length} 个）` }}
          </button>
        </div>
      </section>
    </div>

    <!-- Error banner -->
    <p v-if="error" class="rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
      {{ error }}
    </p>

    <!-- Instrument list -->
    <section class="rounded-lg border border-gray-200 bg-white">
      <header class="flex items-center justify-between border-b border-gray-100 px-4 py-3">
        <h3 class="flex items-center gap-2 text-sm font-semibold text-gray-700">
          {{ labelOf(activeType) }}列表
          <span class="rounded-full bg-gray-100 px-2 py-0.5 text-xs font-medium text-gray-500">
            {{ currentTypeCount }}
          </span>
        </h3>
        <button
          type="button"
          :disabled="loading"
          class="rounded-md p-1.5 text-gray-400 transition-colors hover:bg-gray-100 hover:text-gray-600 disabled:opacity-50"
          title="刷新"
          @click="loadAll"
        >
          <svg
            class="h-4 w-4"
            :class="loading ? 'animate-spin' : ''"
            fill="none"
            viewBox="0 0 24 24"
            stroke="currentColor"
            stroke-width="2"
          >
            <path stroke-linecap="round" stroke-linejoin="round" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
          </svg>
        </button>
      </header>

      <!-- Filter bar -->
      <div class="flex flex-wrap items-center gap-2 border-b border-gray-100 px-4 py-2.5">
        <div class="relative min-w-0 flex-1">
          <svg class="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-gray-400" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M21 21l-4.35-4.35M11 19a8 8 0 100-16 8 8 0 000 16z" />
          </svg>
          <input
            v-model="searchQuery"
            type="text"
            placeholder="搜索代码或名称"
            class="w-full rounded-md border border-gray-300 py-1.5 pl-8 pr-3 text-sm focus:border-blue-500 focus:outline-none"
          />
        </div>
        <select
          v-model="groupFilter"
          class="shrink-0 rounded-md border border-gray-300 px-2 py-1.5 text-sm text-gray-700 focus:border-blue-500 focus:outline-none"
        >
          <option value="all">全部分组</option>
          <option value="none">未分组</option>
          <option v-for="group in activeGroups" :key="group.id" :value="String(group.id)">
            {{ group.name }}
          </option>
        </select>
        <button
          v-if="isFiltering"
          type="button"
          class="shrink-0 text-sm text-gray-500 hover:text-gray-700"
          @click="clearFilters"
        >
          清除
        </button>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-3 border-b border-gray-100 px-4 py-2.5 text-sm text-gray-500">
        <span>
          共 {{ totalInstruments }} 条，显示第 {{ pageStart }} - {{ pageEnd }} 条，当前第 {{ page }} / {{ totalPages }} 页
        </span>
        <div class="flex items-center gap-2">
          <button
            type="button"
            class="rounded-md border border-gray-300 px-2.5 py-1 text-sm text-gray-700 disabled:cursor-not-allowed disabled:opacity-40"
            :disabled="page <= 1 || loading"
            @click="goPrevPage"
          >
            上一页
          </button>
          <button
            type="button"
            class="rounded-md border border-gray-300 px-2.5 py-1 text-sm text-gray-700 disabled:cursor-not-allowed disabled:opacity-40"
            :disabled="page >= totalPages || loading"
            @click="goNextPage"
          >
            下一页
          </button>
        </div>
      </div>

      <div class="overflow-x-auto">
        <table class="w-full min-w-[720px] text-left text-sm">
          <thead class="bg-gray-50 text-xs uppercase text-gray-500">
            <tr>
              <th class="px-4 py-3 font-medium">品种</th>
              <th v-if="activeType !== 'sector'" class="px-4 py-3 font-medium">代码</th>
              <th class="px-4 py-3 font-medium">名称</th>
              <th class="px-4 py-3 font-medium">分组</th>
              <th class="px-4 py-3 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-gray-100">
            <tr v-if="loading">
              <td :colspan="activeType === 'sector' ? 4 : 5" class="px-4 py-10 text-center text-gray-400">加载中...</td>
            </tr>
            <tr v-else-if="!isFiltering && totalInstruments === 0">
              <td :colspan="activeType === 'sector' ? 4 : 5" class="px-4 py-10 text-center text-gray-400">还没有{{ labelOf(activeType) }}，先在上方添加一个吧。</td>
            </tr>
            <tr v-else-if="instrumentRows.length === 0">
              <td :colspan="activeType === 'sector' ? 4 : 5" class="px-4 py-10 text-center text-gray-400">没有符合当前条件的标的。</td>
            </tr>
            <tr v-for="row in instrumentRows" v-else :key="row.inst.id" class="hover:bg-gray-50">
              <td class="px-4 py-3">
                <span class="inline-flex rounded-full bg-gray-100 px-2 py-0.5 text-xs font-medium text-gray-600">
                  {{ labelOf(row.inst.type) }}
                </span>
              </td>
              <td v-if="activeType !== 'sector'" class="px-4 py-3 font-mono text-gray-700">
                <button
                  v-if="row.inst.type === 'etf'"
                  type="button"
                  class="font-mono text-blue-600 hover:text-blue-800 hover:underline"
                  :title="`查看 ${row.inst.name} 成分股`"
                  @click="openConstituents(row.inst)"
                >
                  {{ row.inst.code }}
                </button>
                <span v-else>{{ row.inst.code }}</span>
              </td>
              <td class="px-4 py-3 text-gray-900">
                <input
                  v-if="editingId === row.inst.id"
                  v-model="editName"
                  type="text"
                  class="w-full rounded-md border border-gray-300 px-2 py-1 text-sm focus:border-blue-500 focus:outline-none"
                  @keyup.enter="saveEdit(row.inst)"
                />
                <button
                  v-else
                  type="button"
                  class="text-left text-blue-600 hover:text-blue-800 hover:underline"
                  :title="`查看 ${row.inst.name} K 线`"
                  @click="openKline(row.inst)"
                >
                  {{ row.inst.name }}
                </button>
              </td>
              <td class="px-4 py-3">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span
                    v-for="group in row.groups"
                    :key="group.id"
                    class="inline-flex items-center gap-1 rounded-full bg-blue-50 px-2 py-0.5 text-xs text-blue-700"
                  >
                    {{ group.name }}
                    <button
                      type="button"
                      class="text-blue-400 hover:text-red-600"
                      :title="`移出分组 ${group.name}`"
                      @click="handleUnassign(row.inst, group)"
                    >
                      ×
                    </button>
                  </span>
                  <select
                    v-if="row.availableGroups.length > 0"
                    :key="row.addKey"
                    class="rounded-md border border-dashed border-gray-300 bg-white px-2 py-0.5 text-xs text-gray-500 focus:border-blue-500 focus:outline-none"
                    @change="handleAssign(row.inst, $event)"
                  >
                    <option value="">+ 添加分组</option>
                    <option v-for="group in row.availableGroups" :key="group.id" :value="group.id">
                      {{ group.name }}
                    </option>
                  </select>
                  <span v-else-if="!row.hasGroups" class="text-xs text-gray-300">—</span>
                </div>
              </td>
              <td class="px-4 py-3 text-right whitespace-nowrap">
                <template v-if="editingId === row.inst.id">
                  <button
                    :disabled="savingEdit"
                    class="mr-2 text-sm font-medium text-blue-600 hover:text-blue-800 disabled:opacity-50"
                    @click="saveEdit(row.inst)"
                  >
                    保存
                  </button>
                  <button class="text-sm text-gray-500 hover:text-gray-700" @click="cancelEdit">
                    取消
                  </button>
                </template>
                <template v-else>
                  <button
                    class="mr-2 text-sm font-medium text-blue-600 hover:text-blue-800"
                    @click="startEdit(row.inst)"
                  >
                    编辑
                  </button>
                  <button class="text-sm font-medium text-red-600 hover:text-red-800" @click="handleDelete(row.inst)">
                    删除
                  </button>
                </template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <KlineModal
      v-if="showKlineModal"
      :symbol="klineSymbol"
      :name="klineName"
      :market="klineMarket"
      @close="showKlineModal = false"
    />

    <ConstituentDialog
      v-if="showConstituents"
      :code="constituentsSymbol"
      :name="constituentsName"
      @close="showConstituents = false"
    />
  </div>
</template>
