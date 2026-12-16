<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { BookOpen, Check, CircleHelp, Moon, RefreshCw, Settings2, Sparkles, Sun, Trash2, X } from 'lucide-vue-next'
import { isDark, themePreference, toggleTheme } from './shared/theme'
import InterviewPlanPanel from './features/interview/InterviewPlanPanel.vue'
import InterviewPage from './features/interview/InterviewPage.vue'
import KnowledgePage from './features/knowledge/KnowledgePage.vue'

type View = 'resumes' | 'interview' | 'knowledge' | 'settings'
type Resume = { id: number; filename: string; content_hash: string; status: string; error: string | null; model: string | null; created_at: string; completed_at: string | null; content?: string; analysis?: { optimization?: { summary: string; improvements: { title: string; issue: string; suggestion: string; example: string }[] }; summary?: string; points?: { title: string; evidence: string; reason: string; priority: 'high' | 'medium' | 'low'; directions: string[] }[] } | null }
type Settings = { model: string; base_url: string; api_key_configured: boolean }

const view = ref<View>('interview')
const interviewActive = ref(false)
const settings = ref<Settings | null>(null)
const modelForm = ref({ model: '', base_url: '', auth_key: '' })
const busy = ref('')
const notice = ref('')
const error = ref('')
const resumes = ref<Resume[]>([])
const selectedResume = ref<Resume | null>(null)
const resumeFile = ref<File | null>(null)
let poll: number | undefined

async function loadResumes() {
  resumes.value = await api<Resume[]>('/resumes')
  if (selectedResume.value) {
    const id = selectedResume.value.id
    const result = await api<Resume>(`/resumes/${id}`)
    if (selectedResume.value?.id === id) selectedResume.value = result
  }
}

async function openResume(id: number) {
  await action('查看简历', async () => {
    selectedResume.value = { ...resumes.value.find(item => item.id === id)! }
    const result = await api<Resume>(`/resumes/${id}`)
    if (selectedResume.value?.id === id) selectedResume.value = result
  })
}

function readResume(event: Event) {
  const input = event.target as HTMLInputElement
  resumeFile.value = input.files?.[0] || null
  input.value = ''
}

async function uploadResume() {
  if (!resumeFile.value || busy.value) return
  busy.value = '上传简历'
  error.value = ''
  notice.value = ''
  try {
    const form = new FormData()
    form.append('file', resumeFile.value)
    const result = await api<{ resume: Resume; reused: boolean }>('/resumes/upload', { method: 'POST', body: form })
    selectedResume.value = result.resume
    resumeFile.value = null
    notice.value = result.reused ? '简历内容未变化，已打开已有版本。可点击“重新评价”使用最新提示词更新结果。' : '简历已保存，正在后台分析。结果会自动更新。'
    await loadResumes()
  } catch (cause) {
    error.value = (cause as Error).message
  } finally {
    busy.value = ''
  }
}

async function retryResume() {
  if (!selectedResume.value) return
  await action('重试简历分析', async () => {
    selectedResume.value = await api<Resume>(`/resumes/${selectedResume.value!.id}/retry`, { method: 'POST' })
  })
}

async function reanalyzeResume() {
  if (!selectedResume.value || busy.value || ['queued', 'running'].includes(selectedResume.value.status)) return
  const id = selectedResume.value.id
  await action('重新评价简历', async () => {
    const result = await api<Resume>(`/resumes/${id}/reanalyze`, { method: 'POST' })
    if (selectedResume.value?.id === id) selectedResume.value = result
    notice.value = '正在使用最新提示词重新评价，深挖分析和优化建议会覆盖原结果。'
    await loadResumes()
  })
}

async function api<T>(path: string, options?: RequestInit): Promise<T> {
  const isFormData = options?.body instanceof FormData
  const response = await fetch('/api' + path, { ...options, headers: { ...(isFormData ? {} : { 'Content-Type': 'application/json' }), ...options?.headers } })
  if (!response.ok) {
    const body = await response.json().catch(() => ({}))
    throw new Error(body.detail || `请求失败 (${response.status})`)
  }
  return response.json()
}

async function refresh() {
  try {
    const config = await api<Settings>('/settings')
    settings.value = config
    if (!modelForm.value.model) modelForm.value = { model: config.model, base_url: config.base_url, auth_key: '' }
    await loadResumes()
  } catch (cause) {
    error.value = (cause as Error).message
  }
}

async function action(label: string, task: () => Promise<unknown>) {
  busy.value = label
  error.value = ''
  notice.value = ''
  try {
    await task()
    notice.value = label + '已完成'
    await refresh()
  } catch (cause) {
    error.value = (cause as Error).message
  } finally {
    busy.value = ''
  }
}

async function saveModelSettings() {
  await action('保存模型设置', async () => {
    const { model, base_url, auth_key } = modelForm.value
    await api('/settings', { method: 'PATCH', body: JSON.stringify({ model, base_url, ...(auth_key ? { auth_key } : {}) }) })
    modelForm.value.auth_key = ''
  })
}

async function clearModelKey() {
  await action('清除密钥', () => api('/settings', { method: 'PATCH', body: JSON.stringify({ model: modelForm.value.model, base_url: modelForm.value.base_url, clear_auth_key: true }) }))
  modelForm.value.auth_key = ''
}

const statusText: Record<string, string> = {
  queued: '排队中', running: '运行中', complete: '已完成', failed: '失败',
}
function time(value?: string | null) { return value ? new Date(value).toLocaleString('zh-CN', { dateStyle: 'medium', timeStyle: 'short' }) : '—' }

onMounted(() => {
  refresh()
  poll = window.setInterval(() => { refresh() }, 5000)
})
onUnmounted(() => { if (poll) window.clearInterval(poll) })
</script>

<template>
  <div class="shell">
    <aside class="sidebar">
      <div class="brand"><div class="brand-mark"><CircleHelp :size="20" /></div><span>面试工作台</span></div>
      <nav aria-label="主导航">
        <button aria-label="简历分析" title="简历分析" :class="{ active: view === 'resumes' }" @click="view = 'resumes'"><Sparkles :size="18" />简历分析</button>
        <button aria-label="模拟面试" title="模拟面试" :class="{ active: view === 'interview' }" @click="view = 'interview'"><CircleHelp :size="18" />模拟面试<span v-if="interviewActive" class="nav-count">进行中</span></button>
        <button aria-label="知识库" title="知识库" :class="{ active: view === 'knowledge' }" @click="view = 'knowledge'"><BookOpen :size="18" />知识库</button>
        <button aria-label="设置" title="设置" :class="{ active: view === 'settings' }" @click="view = 'settings'"><Settings2 :size="18" />设置</button>
      </nav>
      <div class="sidebar-foot">本地工作区</div>
    </aside>

    <main class="main">
      <div v-if="error || notice" class="toast" :class="{ danger: error }"><span>{{ error || notice }}</span><button class="icon-button" title="关闭提示" @click="error = ''; notice = ''"><X :size="16" /></button></div>
      <header class="page-header">
        <div>
          <div class="eyebrow">AI AGENT / 后端研发</div>
          <h1>{{ { resumes: '简历分析', interview: '模拟面试', knowledge: '知识库', settings: '设置' }[view] }}</h1>
        </div>
        <div class="header-actions">
          <button class="icon-button refresh" :title="isDark ? '切换到浅色主题' : '切换到暗色主题'" :aria-label="isDark ? '切换到浅色主题' : '切换到暗色主题'" @click="toggleTheme"><Sun v-if="isDark" :size="18" /><Moon v-else :size="18" /></button>
          <button class="icon-button refresh" title="刷新数据" :disabled="!!busy" @click="refresh"><RefreshCw :size="18" /></button>
        </div>
      </header>
      <InterviewPage v-show="view === 'interview'" @active-change="interviewActive = $event" />
      <KnowledgePage v-if="view === 'knowledge'" />

      <template v-if="view === 'resumes'">
        <section class="settings-section">
          <h2>上传或更新简历</h2>
          <p class="muted">支持 PDF、MD、HTML，最大 10MB。先提取文本，再根据内容判断是否更新；相同内容复用已有分析，更新后保留历史版本。扫描版 PDF 请先 OCR。</p>
          <p class="muted">简历文本和分析保存在本机，分析时会发送到设置页配置的模型服务。</p>
          <label>选择简历<input type="file" accept=".pdf,.md,.html" :disabled="!!busy" @change="readResume" /></label>
          <p v-if="resumeFile">已选择：{{ resumeFile.name }}</p>
          <button class="primary" :disabled="!resumeFile || !!busy" @click="uploadResume"><Sparkles :size="16" />上传并分析</button>
        </section>
        <div class="resume-layout">
          <section class="settings-section resume-versions">
            <h2>简历版本</h2>
            <p v-if="!resumes.length" class="empty">上传简历后，在这里查看分析和历史版本。</p>
            <button v-for="resume in resumes" :key="resume.id" class="resume-version" :class="{ chosen: selectedResume?.id === resume.id }" :disabled="!!busy" @click="openResume(resume.id)">
              <strong>#{{ resume.id }} · {{ resume.filename }}</strong>
              <span>{{ time(resume.created_at) }}</span>
              <span class="badge" :class="resume.status">{{ statusText[resume.status] }}</span>
            </button>
          </section>
          <section v-if="selectedResume" :key="selectedResume.id" class="settings-section resume-analysis" aria-live="polite">
            <h2>#{{ selectedResume.id }} · {{ selectedResume.filename }}</h2>
            <p class="resume-hash muted">SHA-256：{{ selectedResume.content_hash }}</p>
            <button class="secondary" :disabled="!!busy || ['queued', 'running'].includes(selectedResume.status)" @click="reanalyzeResume">重新评价</button>
            <p class="muted">重新评价会使用最新提示词，覆盖此简历的深挖分析和优化建议。</p>
            <p v-if="selectedResume.status === 'queued' || selectedResume.status === 'running'" class="muted">正在分析简历，可离开页面，结果会自动更新。</p>
            <template v-if="selectedResume.status === 'failed'"><p class="inline-error">{{ selectedResume.error }}</p><button class="secondary" :disabled="!!busy" @click="retryResume">重试分析</button></template>
            <template v-if="selectedResume.analysis">
              <p v-if="selectedResume.analysis.summary">{{ selectedResume.analysis.summary }}</p>
              <p class="muted">分析模型：{{ selectedResume.model }} · {{ time(selectedResume.completed_at) }}</p>
              <details v-if="selectedResume.analysis.points?.length" class="resume-result"><summary>简历深挖 · {{ selectedResume.analysis.points.length }} 个重点</summary>
              <article v-for="(point, index) in selectedResume.analysis.points" :key="index" class="resume-point">
                <div class="resume-point-title"><h3>{{ index + 1 }}. {{ point.title }}</h3><span class="badge">{{ { high: '高优先级', medium: '中优先级', low: '低优先级' }[point.priority] }}</span></div>
                <blockquote>{{ point.evidence }}</blockquote>
                <p>{{ point.reason }}</p>
                <strong>追问方向</strong>
                <ul><li v-for="direction in point.directions" :key="direction">{{ direction }}</li></ul>
              </article>
              </details>
              <details v-if="selectedResume.analysis.optimization" class="resume-result">
                <summary>优化建议 · {{ selectedResume.analysis.optimization.improvements.length }} 项</summary>
                <p>{{ selectedResume.analysis.optimization.summary }}</p>
                <article v-for="(item, index) in selectedResume.analysis.optimization.improvements" :key="index" class="resume-point">
                  <h3>{{ index + 1 }}. {{ item.title }}</h3>
                  <p><strong>当前问题：</strong>{{ item.issue }}</p>
                  <p><strong>修改建议：</strong>{{ item.suggestion }}</p>
                  <strong>改写示例</strong><blockquote>{{ item.example }}</blockquote>
                </article>
              </details>
            </template>
            <button v-if="selectedResume.status === 'complete' && !selectedResume.analysis?.optimization" class="secondary" :disabled="!!busy" @click="retryResume">生成优化建议</button>
            <InterviewPlanPanel :resume-id="selectedResume.id" :resume-status="selectedResume.status" :analysis-updated-at="selectedResume.completed_at" />
            <details v-if="selectedResume.content"><summary>查看提取的简历文本</summary><pre class="resume-text">{{ selectedResume.content }}</pre></details>
          </section>
        </div>
      </template>

      <template v-else-if="view === 'settings'">
        <section class="settings-section">
          <h2>外观</h2>
          <label for="theme-preference">主题</label>
          <select id="theme-preference" v-model="themePreference"><option value="system">跟随系统</option><option value="light">浅色</option><option value="dark">暗色</option></select>
          <p class="muted">选择后立即生效，并自动保存在当前浏览器。</p>
        </section>
        <section class="settings-section">
          <h2>模型连接</h2>
          <label>OpenAI 兼容 API 地址<input v-model="modelForm.base_url" placeholder="https://api.openai.com/v1" autocomplete="url" /></label>
          <label>模型名称<input v-model="modelForm.model" placeholder="gpt-4.1-mini" /></label>
          <label>Auth-key<input v-model="modelForm.auth_key" type="password" autocomplete="new-password" :placeholder="settings?.api_key_configured ? '已配置，留空则保持原密钥' : '输入模型服务密钥'" /></label>
          <div class="setting-line"><span>密钥状态</span><span class="badge" :class="settings?.api_key_configured ? 'connected' : 'disabled'">{{ settings?.api_key_configured ? '已配置' : '未配置' }}</span></div>
          <div class="action-bar"><button class="primary" :disabled="!!busy" @click="saveModelSettings"><Check :size="16" />保存设置</button><button class="secondary" :disabled="!!busy || !settings?.api_key_configured" @click="action('测试模型连接', () => api('/settings/test', { method: 'POST' }))"><RefreshCw :size="16" />测试连接</button><button v-if="settings?.api_key_configured" class="danger-button" :disabled="!!busy" @click="clearModelKey"><Trash2 :size="16" />清除密钥</button></div>
        </section>
      </template>
    </main>
  </div>
</template>
