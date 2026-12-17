<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { createJob, isReplacementConflict, KnowledgeError, uploadMaterials } from './api'
import { formatTime, stageLabels, stateLabels } from './types'
import type { Job, Material, Stage } from './types'

const props = defineProps<{ materials: Material[]; checked: string[]; model: string; jobs: Job[]; current: Job | null; running: boolean; statusUnknown?: boolean }>()
const emit = defineEmits<{ changed: []; created: [job: Job]; select: [id: string]; unavailable: [message: string]; busy: [value: boolean] }>()
const files = ref<File[]>([])
const fileInput = ref<HTMLInputElement | null>(null)
const uploadBusy = ref(false)
const jobBusy = ref(false)
const replacePending = ref(false)
const error = ref('')
const notice = ref('')
const scope = ref('all')
const stage = ref<Stage>('extract')
const confirmation = ref<{ ids: string[]; stage: Stage; model: string } | null>(null)
const scopeIds = computed(() => scope.value === 'all' ? props.materials.map(item => item.id) : [...props.checked])
const blocked = computed(() => props.running || !!props.statusUnknown)
const countLabels: Record<string, string> = {
  calls: '模型调用', cached: '缓存复用', skipped: '跳过', committed: '已提交', failed: '失败',
  discarded: '丢弃', candidates: '有候选资料', missing_candidates: '缺少候选资料', published: '已发布资料',
}
let disposed = false
let revision = 0

function progressText(job: Job): string | null {
  const progress = job.progress
  return progress && Number.isFinite(progress.completed) && Number.isFinite(progress.total)
    ? `${progress.completed} / ${progress.total}` : null
}

function report(cause: unknown) {
  error.value = (cause as Error).message
  if (cause instanceof KnowledgeError && cause.code === 'unconfigured') emit('unavailable', cause.message)
}

function validateFiles(values: File[]): string {
  if (!values.length || values.length > 20) return '请上传 1 至 20 个 PDF 文件'
  if (values.reduce((sum, file) => sum + file.size, 0) > 50 * 1024 * 1024) return '上传文件总大小不能超过 50 MiB'
  const names = new Set<string>()
  for (const file of values) {
    const name = file.name.normalize('NFC')
    if (!name || [...name].length > 255 || /[/\\\u0000-\u001f]/u.test(name)
      || name.toLowerCase() === '.pdf' || !name.toLowerCase().endsWith('.pdf') || names.has(name)) return 'PDF 文件名无效或重复'
    names.add(name)
  }
  return ''
}

function chooseFiles(event: Event) {
  const input = event.target as HTMLInputElement
  const values = Array.from(input.files || [])
  error.value = validateFiles(values)
  files.value = error.value ? [] : values
  notice.value = ''
  replacePending.value = false
}

async function upload(replace = false) {
  if (uploadBusy.value || jobBusy.value || blocked.value || (replace && !replacePending.value)) return
  const validation = validateFiles(files.value)
  if (validation) { error.value = validation; return }
  const current = revision
  uploadBusy.value = true
  emit('busy', true)
  error.value = ''
  notice.value = ''
  replacePending.value = false
  try {
    const result = await uploadMaterials(files.value, replace)
    if (disposed || current !== revision) return
    files.value = []
    if (fileInput.value) fileInput.value.value = ''
    notice.value = `已导入 ${result.imported} 条资料。`
    emit('changed')
  } catch (cause) {
    if (disposed || current !== revision) return
    if (!replace && isReplacementConflict(cause)) replacePending.value = true
    else report(cause)
  } finally {
    if (!disposed) {
      uploadBusy.value = false
      emit('busy', false)
    }
  }
}

function confirmJob() {
  if (jobBusy.value || uploadBusy.value || blocked.value || !scopeIds.value.length) return
  confirmation.value = { ids: [...scopeIds.value], stage: stage.value, model: props.model }
}

async function startJob() {
  if (!confirmation.value || jobBusy.value || uploadBusy.value || blocked.value) return
  const pending = confirmation.value
  const current = revision
  jobBusy.value = true
  emit('busy', true)
  confirmation.value = null
  error.value = ''
  notice.value = ''
  try {
    // Freeze the approved IDs so the budget confirmation always matches the submitted scope.
    const result = await createJob({ ids: pending.ids }, pending.stage, pending.model)
    if (disposed || current !== revision) return
    emit('created', { ...result, stage: pending.stage, created: null, progress: null, error: null })
    notice.value = '加工批次已创建，可离开页面，重新进入后会继续查询。'
  } catch (cause) {
    if (!disposed && current === revision) report(cause)
  } finally {
    if (!disposed) {
      jobBusy.value = false
      emit('busy', false)
    }
  }
}

watch(() => [scope.value, stage.value, props.checked.join(','), props.materials.map(item => item.id).join(','), props.model], () => {
  confirmation.value = null
})
watch(() => props.model, () => { revision++; replacePending.value = false; error.value = ''; notice.value = '' })
watch(blocked, value => { if (value) { confirmation.value = null; replacePending.value = false } })
onBeforeUnmount(() => {
  disposed = true
  revision++
  if (uploadBusy.value || jobBusy.value) emit('busy', false)
})
</script>

<template>
  <div>
    <p v-if="error" class="inline-error" role="alert">{{ error }}</p>
    <p v-if="notice" class="notice" role="status">{{ notice }}</p>
    <section class="settings-section">
      <h2>导入 PDF</h2>
      <p class="muted">1–20 个 PDF，合计不超过 50 MiB，文件名不得重复。导入只解析文件，不调用模型；不支持增量追加。</p>
      <label>选择 PDF 文件<input ref="fileInput" type="file" accept=".pdf" multiple :disabled="uploadBusy || jobBusy || blocked || replacePending" @change="chooseFiles" /></label>
      <ul v-if="files.length" class="file-list"><li v-for="file in files" :key="file.name">{{ file.name }} · {{ (file.size / 1024 / 1024).toFixed(2) }} MiB</li></ul>
      <button class="primary" :disabled="!files.length || uploadBusy || jobBusy || blocked || replacePending" @click="upload()">{{ uploadBusy ? '正在导入…' : '上传并导入' }}</button>
      <p v-if="running" class="muted">已有加工批次正在运行，结束后才能导入或启动其他批次。</p>
      <p v-if="statusUnknown" class="muted">批次状态未知，请先使用上方按钮重新查询。</p>
      <div v-if="replacePending" class="confirmation" role="alert">
        <p>知识库已有材料。继续将全量替换全部现有材料，不是追加导入。只有本次选择的 PDF 会组成新资料库；历史审核记录仍保留。</p>
        <div class="action-bar">
          <button class="danger-button" :disabled="uploadBusy || blocked" @click="upload(true)">确认全量替换</button>
          <button class="secondary" :disabled="uploadBusy" @click="replacePending = false">取消</button>
        </div>
      </div>
    </section>
    <section class="settings-section">
      <h2>发起加工批次</h2>
      <p class="muted">所选资料和候选引文将发送到设置页配置的模型服务。启动加工会消耗模型预算。</p>
      <label>资料范围
        <select v-model="scope" :disabled="jobBusy || uploadBusy || blocked">
          <option value="all">全部资料（{{ materials.length }} 份）</option>
          <option value="checked">已勾选资料（{{ checked.length }} 份）</option>
        </select>
      </label>
      <label>加工阶段
        <select v-model="stage" :disabled="jobBusy || uploadBusy || blocked">
          <option value="extract">提炼</option><option value="review">复核</option><option value="all">提炼并复核</option>
        </select>
      </label>
      <button class="primary" :disabled="!scopeIds.length || jobBusy || uploadBusy || blocked || !!confirmation" @click="confirmJob">{{ jobBusy ? '正在创建…' : '启动加工…' }}</button>
      <div v-if="confirmation" class="confirmation" role="alert">
        <p>确认对 {{ confirmation.ids.length }} 份资料执行“{{ stageLabels[confirmation.stage] }}”？此操作会消耗模型预算。复核模型：{{ confirmation.model || '沿用提炼模型' }}。</p>
        <div class="action-bar"><button class="primary" :disabled="jobBusy || blocked" @click="startJob">确认启动</button><button class="secondary" @click="confirmation = null">取消</button></div>
      </div>
    </section>
    <section class="settings-section">
      <h2>批次进度</h2>
      <template v-if="current">
        <p><span class="badge" :class="statusUnknown && current.state === 'running' ? 'pending' : current.state === 'succeeded' ? 'complete' : current.state">{{ statusUnknown && current.state === 'running' ? '状态未知（上次为运行中）' : stateLabels[current.state] }}</span> · {{ current.stage ? stageLabels[current.stage] : '历史阶段未知' }} · {{ formatTime(current.created) }}</p>
        <p class="muted job-id">{{ current.id }}</p>
        <p v-if="progressText(current)">已处理 {{ progressText(current) }} 份资料（含失败资料）</p>
        <p v-else class="muted">批次进度不可用。</p>
        <p v-if="current.error" class="inline-error">{{ current.error }}</p>
        <div v-for="(counts, name) in current.progress?.counts" :key="name" class="stage-counts">
          <h3>{{ stageLabels[name as Stage] || name }}</h3>
          <dl><template v-for="(count, key) in counts" :key="key"><dt>{{ countLabels[key] || key }}</dt><dd>{{ count }}</dd></template></dl>
        </div>
      </template>
      <p v-else class="empty">暂无加工批次。</p>
    </section>
    <section class="settings-section">
      <h2>最近批次 · 最多 20 个</h2>
      <p v-if="!jobs.length" class="empty">暂无批次记录。</p>
      <button v-for="job in jobs" :key="job.id" class="job-row" :class="{ chosen: current?.id === job.id }" @click="emit('select', job.id)">
        <span>{{ job.stage ? stageLabels[job.stage] : '历史阶段未知' }} · {{ statusUnknown && job.state === 'running' ? '状态未知（上次为运行中）' : stateLabels[job.state] }}</span>
        <span class="muted">{{ formatTime(job.created) }} · {{ progressText(job) || '进度不可用' }}</span>
        <span v-if="job.error" class="inline-error">{{ job.error }}</span>
      </button>
    </section>
  </div>
</template>

<style scoped>
.settings-section { max-width: none; }
.confirmation { margin-top: 16px; padding: 14px; background: var(--warning-soft); color: var(--warning-ink); border: 1px solid var(--border); border-radius: 6px; line-height: 1.7; }
.confirmation p { margin-top: 0; }
.confirmation .action-bar { margin-bottom: 0; }
.inline-error { color: var(--danger-ink); overflow-wrap: anywhere; }
.notice { color: var(--success-ink); }
.file-list { font-size: 13px; overflow-wrap: anywhere; line-height: 1.8; }
.stage-counts { margin: 16px 0; padding: 12px; background: var(--surface-muted); border-radius: 6px; }
h3 { margin: 0 0 12px; font-size: 14px; }
dl { display: grid; grid-template-columns: minmax(100px, 1fr) 1fr; gap: 8px; margin: 0; font-size: 13px; }
dd { margin: 0; }
.job-row { display: flex; flex-direction: column; gap: 8px; width: 100%; padding: 14px; margin: 10px 0; text-align: left; background: var(--surface); border: 1px solid var(--border); border-radius: 6px; }
.job-row.chosen { border-color: var(--accent); background: var(--accent-soft); }
.job-id { overflow-wrap: anywhere; }
</style>
