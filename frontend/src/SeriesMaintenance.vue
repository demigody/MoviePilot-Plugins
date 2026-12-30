<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'

const props = defineProps({ servers: Array, request: Function })
const server = ref(''), libraries = ref([]), selected = ref([]), limit = ref(''), adopt = ref('')
const trial = ref(false)
const automatic = ref(false), busy = ref(false), error = ref(''), notice = ref('')
const plan = ref(null), state = ref({}), confirmed = ref(false)
const latest = computed(() => state.value.snapshots?.at(-1))
const emby = computed(() => props.servers.filter(item => item.kind === 'emby'))
const expanded = ref(false), restored = ref(false)
let active = true
onUnmounted(() => { active = false })
watch([server, selected, limit, adopt, automatic, trial], () => { plan.value = null; confirmed.value = false })

async function refresh() {
  state.value = await props.request('get', 'series')
}
async function opened(event) {
  expanded.value = event.target.open
  if (!expanded.value) return
  try { await refresh() } catch (e) { error.value = e.message }
}
async function selectServer(id) {
  selected.value = []; libraries.value = []; server.value = id; error.value = ''
  if (!id) return
  try {
    const result = await props.request('post', 'libraries', { server_id: id })
    if (id === server.value) libraries.value = result.items.filter(item => item.collection_type === 'movies')
  } catch (e) { if (id === server.value) error.value = e.message }
}
function selection() {
  const targets = {}
  for (const entry of adopt.value.trim().split(/[,，\s]+/).filter(Boolean)) {
    if (!/^[1-9]\d*=[1-9]\d*$/.test(entry)) throw Error('接管格式应为系列编号=远端合集编号')
    const [cid, remote] = entry.split('=')
    if (targets[cid]) throw Error('接管系列编号重复')
    targets[cid] = remote
  }
  if (trial.value && !/^[1-9]\d*$/.test(limit.value.trim())) throw Error('试迁需指定一个系列编号')
  return { ...(trial.value ? { trial: true } : {}), server_id: server.value, library_ids: selected.value, automatic: automatic.value,
    series_ids: limit.value.trim().split(/[,，\s]+/).filter(Boolean), adopt: targets }
}
async function run(action) {
  if (busy.value) return
  error.value = notice.value = ''
  busy.value = true
  try {
    const fields = action === 'preview' ? selection() : action === 'apply' ? { token: plan.value.token }
      : action === 'rollback' ? { snapshot_id: latest.value.id }
        : action === 'reconcile' ? { pending_id: state.value.pending.id } : {}
    plan.value = null; confirmed.value = false
    const job = await props.request('post', 'series', { action, ...fields })
    while (active) {
      const result = await props.request('get', 'job', { job_id: job.job_id })
      if (result.status === 'success') {
        if (action === 'preview') plan.value = result.series
        else if (action === 'apply') notice.value = '已完成 ' + result.series.applied.length + ' 个系列的变更。'
        else if (action === 'reconcile') { restored.value = false; notice.value = '已核验原状并解除暂停。' }
        else if (result.series.released) notice.value = '已解除管理，远端合集仍保留。'
        else notice.value = action === 'disable' ? '已停止入库维护。' : '已恢复原成员。'
        break
      }
      if (result.status !== 'running') throw Error(result.reason || '任务中断，请核对快照。')
      await new Promise(resolve => setTimeout(resolve, 1500))
    }
  } catch (e) { error.value = e.message }
  finally {
    busy.value = false
    if (active) {
      try { await refresh() } catch (e) { error.value ||= e.message }
    }
  }
}
</script>

<template>
  <details class="settings-section" @toggle="opened">
    <summary class="text-subtitle-1 font-weight-bold cursor-pointer">TMDB 系列维护</summary>
    <div v-if="expanded" class="d-flex flex-column ga-3 mt-3">
      <p>按已刮削的 TMDB 电影编号查询系列，至少两个不同编号才成组。不会订阅缺片，也不会按名称接管。请先小范围预览。</p>
      <VAlert v-if="error" type="error" variant="tonal">{{ error }}</VAlert>
      <VAlert v-if="notice" type="success" variant="tonal">{{ notice }}</VAlert>
      <VAlert v-if="state.pending" type="warning" variant="tonal">写入结果待核对，已阻止后续写入。请检查下方快照。</VAlert>
      <div v-if="state.automatic" class="d-flex ga-2 flex-wrap align-center">
        入库维护中 · {{ state.automatic.selection.server_id }} · 库 {{ state.automatic.selection.library_ids.join('、') }}
        · 系列 {{ state.automatic.selection.series_ids.join('、') || '全部' }}
        <VBtn variant="outlined" :disabled="busy" @click="run('disable')">停止入库维护</VBtn>
      </div>
      <VSelect label="Emby 服务器" :items="emby" item-title="name" item-value="id" :model-value="server"
        :disabled="busy" hide-details @update:model-value="selectServer" />
      <VSelect v-model="selected" label="电影库" :items="libraries" item-title="name" item-value="id"
        :disabled="busy || !libraries.length" multiple chips hide-details />
      <VTextField v-model="limit" label="仅指定 TMDB 系列编号（逗号分隔，留空为全库）" :disabled="busy" hide-details />
      <VTextField v-model="adopt" label="本次明确接管（系列编号=远端合集编号，逗号分隔）" :disabled="busy" hide-details />
      <VCheckbox v-model="trial" label="仅试迁一个已有合集（只增补，需独立核实来源和管理权限）"
        :disabled="busy || automatic" hide-details />
      <VAlert v-if="trial && state.automatic" type="warning" variant="tonal" density="compact" role="status">入库维护已开启，可预览，不能应用试迁</VAlert>
      <VCheckbox v-model="automatic" label="应用后按本范围维护新入库电影，替换当前自动范围（不勾选则保持原设置）"
        :disabled="busy || trial" hide-details />
      <div><VBtn variant="tonal" :loading="busy" :disabled="!selected.length" @click="run('preview')">预览系列差异</VBtn></div>
      <template v-if="plan">
        <p v-if="plan.coverage">电影库共 {{ plan.coverage.total }} 条，范围外 {{ plan.coverage.outside }} 条，
          已查询 {{ plan.coverage.confirmed }} 条（{{ plan.coverage.distinct }} 部不同电影），
          未查询成功 {{ plan.coverage.unconfirmed }} 条。</p>
        <VAlert v-if="plan.blocked_reason" type="warning" variant="tonal">{{ plan.blocked_reason }}</VAlert>
        <VAlert v-if="plan.changes.some(row => row.action === 'create')" type="warning" variant="tonal">
          新建合集无法完整撤销，只能解除管理并保留远端对象和成员。需要可回滚时请改用试迁。
        </VAlert>
        <p>系列计划 {{ plan.changes.length }} 项，跳过 {{ plan.skipped.length }} 项。成员显示为远端编号 / TMDB 电影编号。</p>
        <div class="overflow-auto" style="max-height: 22rem">
          <div v-for="row in plan.changes" :key="row.series" class="mb-3">
            <strong>{{ row.name }} · TMDB {{ row.series }} · {{ { create:'新建', adopt:'接管', update:'更新', unchanged:'不变' }[row.action] }}</strong>
            <span v-if="row.before"> · 远端 {{ row.before.remote_id }} {{ row.before.name }}</span>
            <p v-if="row.add.length">增补 {{ row.add.map(id => id + ' / ' + row.after[id]).join('、') }}</p>
            <p v-if="row.remove.length">移除 {{ row.remove.map(id => id + ' / ' + row.before.members[id]).join('、') }}</p>
            <p v-if="row.action === 'adopt'">接管后成员 {{ Object.entries(row.after).map(pair => pair.join(' / ')).join('、') }}</p>
          </div>
          <p v-for="(item, index) in plan.skipped" :key="index">{{ item.series ? '系列 ' + item.series : '条目 ' + item.item }} · {{ item.reason }}</p>
        </div>
        <VCheckbox v-if="!plan.blocked" v-model="confirmed" label="我已核对目标、接管与成员差异，确认执行（需启用插件）" hide-details />
        <div><VBtn color="primary" :disabled="!confirmed || busy || plan.blocked" @click="run('apply')">应用本次预览</VBtn></div>
      </template>
      <details v-if="latest || state.pending">
        <summary>恢复记录与待核对快照</summary>
        <pre class="overflow-auto" style="max-height: 18rem">{{ JSON.stringify({ pending: state.pending, snapshots: state.snapshots }, null, 2) }}</pre>
        <VBtn v-if="latest?.before" :disabled="busy || !!state.pending || !!state.automatic" variant="outlined"
          @click="run('rollback')">回滚最近一次已有合集变更 · {{ latest.before.name }} #{{ latest.before.remote_id }}</VBtn>
        <VBtn v-else-if="latest" :disabled="busy || !!state.pending || !!state.automatic" variant="outlined"
          @click="run('rollback')">仅解除新建合集管理并保留内容 · {{ latest.after.name }} #{{ latest.after.remote_id }}</VBtn>
        <template v-if="state.pending">
          <VCheckbox v-model="restored" label="已停用自动维护，确认没有在途请求，并已人工恢复写前状态" hide-details />
          <VBtn :disabled="busy || !!state.automatic || !restored" @click="run('reconcile')">重新核验原状并解除暂停</VBtn>
        </template>
      </details>
    </div>
  </details>
</template>
