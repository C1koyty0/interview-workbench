<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { getJob, getJobs, getMaterials, getPublished, KnowledgeError } from './api'
import KnowledgeMaterials from './KnowledgeMaterials.vue'
import KnowledgeMaterial from './KnowledgeMaterial.vue'
import KnowledgeProcessing from './KnowledgeProcessing.vue'
import type { Job, Material, Published } from './types'

type Tab = 'materials' | 'processing' | 'published'
const tab = ref<Tab>('materials')
const tabs: { id: Tab; label: string }[] = [
  { id: 'materials', label: '资料与复核' }, { id: 'processing', label: '导入与加工' }, { id: 'published', label: '已发布' },
]

function stored(key: string): string {
  try { return localStorage.getItem(key) || '' } catch { return '' }
}
function persist(key: string, value: string) {
  try { localStorage.setItem(key, value) } catch { storageError.value = '浏览器无法保存偏好，复核模型仅在本次页面内有效。' }
}

const model = ref(stored('knowledge.reviewModel'))
const modelDraft = ref(model.value)
const materials = ref<Material[]>([])
const published = ref<Published[]>([])
const jobs = ref<Job[]>([])
const selected = ref('')
const checked = ref<string[]>([])
const selectedJob = ref('')
const loading = ref(false)
const loaded = ref(false)
const setupRequired = ref(false)
const errors = ref<Record<string, string>>({})
const error = computed(() => [...new Set(Object.values(errors.value).filter(Boolean))].join('；'))
const storageError = ref('')
const pendingMutations = ref(0)
const detailVersion = ref(0)
const trackedJob = ref<Job | null>(null)
const statusUnknown = ref(false)
const pollFailures = ref(0)
const trackingLoading = ref(false)
const busy = computed(() => pendingMutations.value > 0)
const running = computed(() => trackedJob.value?.state === 'running' ? trackedJob.value : undefined)
const currentJob = computed(() => trackedJob.value?.id === selectedJob.value
  ? trackedJob.value : jobs.value.find(job => job.id === selectedJob.value) || null)
const publishedGroups = computed(() => {
  const groups = new Map<string, Published[]>()
  for (const item of published.value) {
    const group = groups.get(item.domain) || []
    group.push(item)
    groups.set(item.domain, group)
  }
  return [...groups].map(([domain, items]) => ({ domain, items }))
})
let revision = 0
let pollRevision = 0
let disposed = false
let poll: number | undefined
let reconcileOnly = false

function stopPolling() { window.clearTimeout(poll) }
function unavailable(message: string) {
  errors.value.config = message
  setupRequired.value = true
  stopPolling()
  pollRevision++
  trackingLoading.value = false
}
function report(source: string, cause: unknown) {
  errors.value[source] = (cause as Error).message
  if (cause instanceof KnowledgeError && cause.code === 'unconfigured') {
    unavailable(cause.message)
  }
}
function mutation(value: boolean) {
  pendingMutations.value = Math.max(0, pendingMutations.value + (value ? 1 : -1))
}

function schedulePoll(current: number) {
  stopPolling()
  const job = running.value
  if (!disposed && !setupRequired.value && !statusUnknown.value && current === pollRevision && job) {
    poll = window.setTimeout(() => {
      poll = undefined
      void pollJob(job.id, current)
    }, 2000)
  }
}

function upsertJob(job: Job) {
  jobs.value = jobs.value.some(item => item.id === job.id)
    ? jobs.value.map(item => item.id === job.id ? job : item)
    : [job, ...jobs.value].slice(0, 20)
}

function trackJob(job: Job) {
  stopPolling()
  pollRevision++
  trackedJob.value = job
  upsertJob(job)
  pollFailures.value = 0
  statusUnknown.value = false
  trackingLoading.value = false
  errors.value.poll = ''
  reconcileOnly = false
  schedulePoll(pollRevision)
}

function applyJobs(batches: Job[], resume = false) {
  jobs.value = batches
  const updated = batches.find(job => job.id === trackedJob.value?.id)
  if (updated && updated.state !== 'running') {
    const finished = !!running.value
    trackJob(updated)
    if (finished) void reload()
  } else if (running.value) {
    if (updated) {
      if (resume) trackJob(updated)
      else trackedJob.value = updated
    }
  } else {
    const active = batches.find(job => job.state === 'running')
    if (active) trackJob(active)
    else {
      statusUnknown.value = false
      errors.value.poll = ''
    }
  }
  if (!currentJob.value) {
    selectedJob.value = running.value?.id || batches[0]?.id || ''
  }
}

function unknownStatus(message: string) {
  stopPolling()
  statusUnknown.value = true
  errors.value.poll = message
}

async function pollJob(id: string, current: number, manual = false) {
  trackingLoading.value = true
  try {
    let result: Job | undefined
    if (!reconcileOnly && id) {
      try {
        result = await getJob(id)
      } catch (cause) {
        if (!(cause instanceof KnowledgeError) || cause.status !== 404) throw cause
        if (disposed || current !== pollRevision || setupRequired.value) return
        reconcileOnly = true
      }
    }
    if (!result) {
      const batches = await getJobs()
      if (disposed || current !== pollRevision || setupRequired.value) return
      jobs.value = batches
      result = batches.find(job => job.id === id)
      const active = batches.find(job => job.state === 'running')
      if (active && active.id !== id) {
        selectedJob.value = active.id
        trackJob(active)
        return
      }
      if (!result) {
        if (id) unknownStatus('该批次已不在最近批次中，状态未知，请重新查询。')
        else {
          statusUnknown.value = false
          errors.value.poll = ''
          pollFailures.value = 0
        }
        return
      }
    }
    if (disposed || current !== pollRevision || setupRequired.value) return
    trackedJob.value = result
    upsertJob(result)
    errors.value.poll = ''
    statusUnknown.value = false
    pollFailures.value = 0
    if (result.state !== 'running') {
      stopPolling()
      void reload()
      return
    }
  } catch (cause) {
    if (disposed || current !== pollRevision || setupRequired.value) return
    report('poll', cause)
    if (setupRequired.value) return
    pollFailures.value++
    if (manual || pollFailures.value >= 5) {
      unknownStatus(`批次状态未知，已停止自动查询：${(cause as Error).message}`)
    }
  } finally {
    if (!disposed && current === pollRevision) trackingLoading.value = false
  }
  if (!disposed && current === pollRevision) schedulePoll(current)
}

async function retryTracking() {
  if (trackingLoading.value) return
  stopPolling()
  const current = ++pollRevision
  pollFailures.value = 0
  reconcileOnly = true
  await pollJob(trackedJob.value?.id || '', current, true)
}

async function reload() {
  const current = ++revision
  const reviewModel = model.value
  const resume = setupRequired.value
  setupRequired.value = false
  loading.value = true
  for (const key of ['materials', 'published', 'jobs', 'config']) errors.value[key] = ''
  const valid = () => !disposed && current === revision
  const load = async (source: string, task: () => Promise<void>) => {
    try {
      await task()
    } catch (cause) {
      if (!valid()) return
      report(source, cause)
      if (source === 'jobs' && !running.value && !setupRequired.value) {
        unknownStatus('批次状态未知，无法确认是否已有运行批次，请重新查询。')
      }
    } finally {
      if (valid() && !setupRequired.value) loaded.value = true
    }
  }
  await Promise.allSettled([load('materials', async () => {
    const library = await getMaterials(reviewModel)
    if (!valid()) return
    materials.value = library
    checked.value = checked.value.filter(id => library.some(item => item.id === id))
    if (!library.some(item => item.id === selected.value)) selected.value = library[0]?.id || ''
    detailVersion.value++
  }), load('published', async () => {
    const knowledge = await getPublished(reviewModel)
    if (valid()) published.value = knowledge
  }), load('jobs', async () => {
    const batches = await getJobs()
    if (valid()) applyJobs(batches, resume)
  })])
  if (valid()) loading.value = false
}

function check(id: string, value: boolean) {
  checked.value = value ? [...new Set([...checked.value, id])] : checked.value.filter(item => item !== id)
}
function applyModel() {
  if (busy.value) return
  modelDraft.value = modelDraft.value.trim()
  if (model.value === modelDraft.value) return
  model.value = modelDraft.value
}
function created(job: Job) {
  selectedJob.value = job.id
  trackJob(job)
  void reload()
}

watch(model, value => {
  persist('knowledge.reviewModel', value)
  materials.value = []
  published.value = []
  loaded.value = false
  void reload()
})
watch(tab, () => { void reload() })
onMounted(() => { void reload() })
onUnmounted(() => { disposed = true; revision++; pollRevision++; stopPolling() })
</script>

<template>
  <div class="knowledge-page">
    <section class="settings-section preferences">
      <form class="model-form" @submit.prevent="applyModel">
        <label>复核模型（可选）<input v-model="modelDraft" placeholder="留空沿用提炼模型" :disabled="busy" @change="applyModel" /></label>
        <button class="secondary" :disabled="busy || modelDraft.trim() === model">应用模型</button>
      </form>
      <p class="muted">复核模型保存在当前浏览器。当前复核模型：{{ model || '沿用提炼模型' }}；读取、加工和人工审核均使用同一选择。</p>
      <p v-if="storageError" class="inline-error">{{ storageError }}</p>
    </section>
    <div class="tab-bar" role="tablist" aria-label="知识库管理">
      <button v-for="item in tabs" :id="'knowledge-tab-' + item.id" :key="item.id" class="secondary"
        role="tab" :aria-selected="tab === item.id" :aria-controls="'knowledge-panel-' + item.id"
        :class="{ chosen: tab === item.id }" :disabled="busy" @click="tab = item.id">{{ item.label }}</button>
      <button class="secondary reload" :disabled="loading || busy" @click="reload">{{ loading ? '正在刷新…' : '刷新知识库' }}</button>
    </div>
    <section v-if="setupRequired" class="settings-section setup" role="alert">
      <h2>请先配置知识库</h2>
      <p>在 <code>.env</code> 设置 <code>INTERVIEW_WORKBENCH_KNOWLEDGE_DB</code>（例如 <code>local/knowledge.db</code>），然后重启后端。</p>
      <p class="muted">{{ error }}</p>
      <button class="secondary" :disabled="loading" @click="reload">重新检查配置</button>
    </section>
    <template v-else>
      <p v-if="error" class="inline-error" role="alert">{{ error }}</p>
      <section v-if="statusUnknown" class="tracking-error" role="alert">
        <p>批次状态未知，已停止自动查询。服务端批次可能仍在运行；确认状态前不能导入或启动其他批次。</p>
        <button class="secondary" :disabled="trackingLoading" @click="retryTracking">{{ trackingLoading ? '正在重新查询…' : '重新查询批次状态' }}</button>
      </section>
      <p v-if="loading && !loaded" class="muted">正在加载知识库…</p>
      <template v-if="loaded">
        <div v-if="tab === 'materials'" id="knowledge-panel-materials" role="tabpanel" aria-labelledby="knowledge-tab-materials" class="material-layout">
          <KnowledgeMaterials :materials="materials" :selected="selected" :checked="checked" :busy="busy"
            @select="selected = $event" @check="check" />
          <KnowledgeMaterial v-if="selected" :id="selected" :version="detailVersion" :model="model"
            @changed="reload" @process="tab = 'processing'" @unavailable="unavailable" @busy="mutation" />
          <p v-else class="empty">选择资料后查看原文和逐条复核。</p>
        </div>
        <KnowledgeProcessing v-else-if="tab === 'processing'" id="knowledge-panel-processing" role="tabpanel" aria-labelledby="knowledge-tab-processing"
          :materials="materials" :checked="checked" :model="model" :jobs="jobs" :current="currentJob" :running="!!running" :status-unknown="statusUnknown"
          @changed="reload" @created="created" @select="selectedJob = $event" @unavailable="unavailable" @busy="mutation" />
        <section v-else id="knowledge-panel-published" role="tabpanel" aria-labelledby="knowledge-tab-published" class="settings-section published">
          <h2>已发布知识</h2>
          <p class="muted">仅展示当前模型与人工决定下准入的结论，不接入面试规划。</p>
          <p v-if="!published.length" class="empty">暂无已发布知识，请先提炼并完成复核。</p>
          <section v-for="group in publishedGroups" :key="group.domain" class="domain-group">
            <h3>{{ group.domain }} · {{ group.items.length }}</h3>
            <article v-for="item in group.items" :key="item.id">
              <h4>{{ item.name }}</h4><p>{{ item.content }}</p>
            </article>
          </section>
        </section>
      </template>
    </template>
  </div>
</template>

<style scoped>
.preferences, .published, .setup { max-width: none; }
.preferences > p { margin: 0 0 12px; }
.model-form { display: flex; align-items: flex-start; gap: 10px; max-width: 640px; }
.model-form label { flex: 1; min-width: 0; }
.model-form button { margin-top: 21px; }
.tab-bar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 24px; }
.chosen { color: var(--accent-ink); background: var(--accent-soft); border-color: var(--accent); }
.reload { margin-left: auto; }
.material-layout { display: grid; grid-template-columns: minmax(210px, 280px) minmax(0, 1fr); gap: 24px; align-items: start; }
.inline-error { color: var(--danger-ink); overflow-wrap: anywhere; }
.tracking-error { margin-bottom: 20px; padding: 14px; color: var(--warning-ink); background: var(--warning-soft); border: 1px solid var(--border); border-radius: 6px; font-size: 13px; line-height: 1.7; }
.setup { line-height: 1.8; overflow-wrap: anywhere; }
.domain-group { margin: 24px 0; }
.domain-group h3 { font-size: 15px; }
.domain-group article { padding: 14px; margin: 12px 0; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); overflow-wrap: anywhere; }
h4 { margin: 0 0 10px; }
.domain-group p { white-space: pre-wrap; line-height: 1.8; margin: 0; font-size: 13px; }
@media (max-width: 1000px) { .material-layout { grid-template-columns: minmax(0, 1fr); } }
@media (max-width: 650px) {
  .model-form { flex-direction: column; }
  .model-form button { margin-top: 0; }
  .reload { margin-left: 0; }
}
</style>
