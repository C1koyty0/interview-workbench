<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { answerInterview, endInterview, enterInterview, getInterview, startInterview, listInterviews, retryInterviewReview } from './api'
import InterviewReviewPanel from './InterviewReviewPanel.vue'
import InterviewPlanPanel from './InterviewPlanPanel.vue'
import type { InterviewSession } from './types'

const emit = defineEmits<{ (event: 'active-change', active: boolean): void }>()
type ResumeOption = { id: number; filename: string; status: string; interview_eligible: boolean }
const resumes = ref<ResumeOption[]>([])
const resumeId = ref<number | ''>('')
const session = ref<InterviewSession | null>(null)
const history = ref<InterviewSession[]>([])
const hasMore = ref(false)
const historyBusy = ref(false)
const token = ref('')
const busy = ref(false)
const error = ref('')
const answer = ref('')
const pending = ref<{ requestId: string; text: string } | null>(null)
const startRequestId = ref<string | null>(null)
const now = ref(Date.now())
const serverOffset = ref(0)
const answerInput = ref<HTMLTextAreaElement | null>(null)
const live = computed(() => !!session.value && ['preparing', 'ready', 'active', 'ending'].includes(session.value.status))
const elapsed = computed(() => session.value?.started_at
  ? Math.max(0, Math.floor(((session.value.ended_at ? Date.parse(session.value.ended_at) : now.value + serverOffset.value) - Date.parse(session.value.started_at)) / 1000)) : 0)
const clockText = computed(() => `${Math.floor(elapsed.value / 60).toString().padStart(2, '0')}:${(elapsed.value % 60).toString().padStart(2, '0')}`)
const canAnswer = computed(() => session.value?.status === 'active' && !session.value.inflight && !pending.value && !session.value.error && !busy.value)
let poll: number | undefined
let timer: number | undefined
let resumePoll: number | undefined
let disposed = false
let polling = false

function apply(result: InterviewSession) {
  session.value = result
  serverOffset.value = Date.parse(result.server_now) - Date.now()
  if (result.access_token) token.value = result.access_token
  const answerIndex = pending.value ? result.messages.findIndex(item => item.request_id === pending.value?.requestId) : -1
  if (result.status === 'ended' || (answerIndex >= 0 && result.messages.slice(answerIndex + 1).some(item => item.role === 'assistant'))) {
    pending.value = null
    answer.value = ''
    void nextTick(() => answerInput.value?.focus())
  }
}

async function loadResumes() {
  try {
    const response = await fetch('/api/resumes')
    if (!response.ok) throw new Error('简历列表加载失败')
    resumes.value = await response.json()
    if (!resumeId.value) resumeId.value = resumes.value.find(item => item.interview_eligible)?.id || ''
  } catch (cause) { error.value = (cause as Error).message }
}

async function pollSession() {
  if (!session.value || (!live.value && !['queued', 'running'].includes(session.value.review_status)) || polling) return
  polling = true
  try {
    const id = session.value.id
    const result = await getInterview(id, token.value)
    if (!disposed && session.value?.id === id && !busy.value) { apply(result); error.value = '' }
  } catch (cause) {
    if (!disposed) error.value = (cause as Error).message
  } finally { polling = false }
}

async function start() {
  if (!resumeId.value || busy.value || live.value) return
  busy.value = true
  error.value = ''
  startRequestId.value ||= crypto.randomUUID()
  try {
    apply(await startInterview(Number(resumeId.value), startRequestId.value))
    startRequestId.value = null
    pending.value = null
    answer.value = ''
  } catch (cause) { error.value = (cause as Error).message }
  finally { busy.value = false }
}

async function enter() {
  if (!session.value || busy.value) return
  busy.value = true
  error.value = ''
  try {
    apply(await enterInterview(session.value.id, token.value))
    await nextTick()
    answerInput.value?.focus()
  } catch (cause) { error.value = (cause as Error).message }
  finally { busy.value = false }
}

async function submit() {
  if (!session.value || busy.value || session.value.inflight) return
  if (!pending.value && !answer.value.trim()) return
  pending.value ||= { requestId: crypto.randomUUID(), text: answer.value.trim() }
  busy.value = true
  error.value = ''
  try { apply(await answerInterview(session.value.id, token.value, pending.value.requestId, pending.value.text)) }
  catch (cause) { error.value = (cause as Error).message }
  finally { busy.value = false }
}

async function finish() {
  if (!session.value || busy.value) return
  busy.value = true
  error.value = ''
  try { apply(await endInterview(session.value.id, token.value)) }
  catch (cause) { error.value = (cause as Error).message }
  finally { busy.value = false }
}

async function loadHistory(more = false) {
  if (historyBusy.value) return
  historyBusy.value = true
  try {
    const result = await listInterviews(more ? history.value.length : 0)
    history.value = more ? [...history.value, ...result.items] : result.items
    hasMore.value = result.has_more
  } catch (cause) { error.value = (cause as Error).message }
  finally { historyBusy.value = false }
}

async function openHistory(id: string) {
  if (live.value || busy.value) return
  busy.value = true
  error.value = ''
  try {
    apply(await getInterview(id))
    pending.value = null
    answer.value = ''
  } catch (cause) { error.value = (cause as Error).message }
  finally { busy.value = false }
}

async function retryReview() {
  if (!session.value || busy.value) return
  busy.value = true
  error.value = ''
  try { apply(await retryInterviewReview(session.value.id)) }
  catch (cause) { error.value = (cause as Error).message }
  finally { busy.value = false }
}

function beforeUnload(event: BeforeUnloadEvent) {
  if (live.value) { event.preventDefault(); event.returnValue = '' }
}
watch(live, value => { emit('active-change', value); if (!value) void loadHistory() }, { immediate: true })
onMounted(() => {
  void loadResumes()
  poll = window.setInterval(pollSession, 1200)
  timer = window.setInterval(() => { now.value = Date.now() }, 1000)
  resumePoll = window.setInterval(() => {
    if (!live.value && resumes.value.some(item => ['queued', 'running'].includes(item.status))) void loadResumes()
  }, 3000)
  window.addEventListener('beforeunload', beforeUnload)
})
onUnmounted(() => {
  disposed = true
  window.clearInterval(poll)
  window.clearInterval(timer)
  window.clearInterval(resumePoll)
  window.removeEventListener('beforeunload', beforeUnload)
})
</script>

<template>
  <div class="interview-page">
    <section v-if="!live" class="settings-section interview-history">
      <h2>面试历史</h2>
      <p class="muted">查看已结束面试的对话与点评。</p>
      <button class="secondary" :disabled="historyBusy" @click="loadHistory()">刷新记录</button>
      <p v-if="!history.length" class="muted">暂无已结束的面试。</p>
      <ul v-else>
        <li v-for="item in history" :key="item.id">
          <button class="secondary" :disabled="busy" @click="openHistory(item.id)">
            {{ item.ended_at ? new Date(item.ended_at).toLocaleString() : '已结束' }} · 简历 #{{ item.resume_id }} · {{ item.rounds }} 轮
            · {{ { complete: '点评完成', failed: '点评未完成', queued: '点评排队中', running: '点评中', skipped: '未生成点评' }[item.review_status] || '待点评' }}
          </button>
        </li>
      </ul>
      <button v-if="hasMore" class="secondary" :disabled="historyBusy" @click="loadHistory(true)">加载更多</button>
    </section>
    <section v-if="!live && session?.status !== 'ended'" class="settings-section interview-setup">
      <h2>开始一场简历面试</h2>
      <p class="muted">选择已完成深挖分析的简历。每场面试使用这份简历已保存的完整计划；准备好本场首问后，再正式进入面试并开始计时。</p>
      <label for="interview-resume">选择简历版本</label>
      <select id="interview-resume" v-model="resumeId" :disabled="busy" @focus="loadResumes">
        <option value="" disabled>请选择已完成深挖的简历</option>
        <option v-for="resume in resumes" :key="resume.id" :value="resume.id" :disabled="!resume.interview_eligible">
          #{{ resume.id }} · {{ resume.filename }}{{ !resume.interview_eligible ? '（深挖未完成）' : resume.status !== 'complete' ? '（深挖已完成）' : '' }}
        </option>
      </select>
      <InterviewPlanPanel v-if="resumeId" :resume-id="Number(resumeId)" :resume-status="resumes.find(item => item.id === resumeId)?.status || ''" :analysis-updated-at="null" />
      <p v-if="!resumes.length" class="muted">请先到“简历分析”上传简历并完成深挖分析。</p>
      <p class="muted">常规 30–60 分钟，90 分钟自动结束。可随时主动结束。刷新或关闭页面后无法继续本场；服务端计时会继续。</p>
      <button class="primary" :disabled="!resumeId || busy" @click="start">{{ busy ? '正在准备…' : '准备开始面试' }}</button>
    </section>
    <p v-if="error" class="inline-error" role="alert">{{ error }}</p>
    <p v-if="session?.status === 'failed'" class="inline-error" role="alert">{{ session.error }}</p>
    <section v-if="session?.status === 'preparing'" class="settings-section" aria-live="polite">
      <h2>正在准备面试</h2><p>正在读取已保存的计划并准备本场首问；首次使用会先生成完整计划。尚未开始计时。</p>
      <button class="secondary" :disabled="busy" @click="finish">取消本次准备</button>
    </section>
    <section v-if="session?.status === 'ready'" class="settings-section" aria-live="polite">
      <h2>面试已准备好</h2><p>请预留 30–60 分钟。正式进入后，面试官将提出第一个问题。</p>
      <div class="interview-actions"><button class="primary" :disabled="busy" @click="enter">正式进入面试</button><button class="secondary" :disabled="busy" @click="finish">取消</button></div>
    </section>
    <template v-if="session && ['active', 'ending', 'ended'].includes(session.status)">
      <section class="interview-status settings-section">
        <div><h2>{{ session.status === 'ended' ? '面试已结束' : session.status === 'ending' ? '正在保存结束结果' : '面试进行中' }}</h2>
          <p class="muted">{{ session.rounds }} 轮交互 · {{ session.status === 'ended' ? '本场用时' : '已进行' }} <strong class="interview-clock">{{ clockText }}</strong></p></div>
        <button v-if="session.status !== 'ended'" class="secondary" :disabled="busy" @click="finish">{{ session.status === 'ending' ? '重试结束保存' : '结束并保存面试' }}</button>
      </section>
      <p v-if="session.status === 'active' && elapsed >= 3600" class="muted">已超过 60 分钟，下一次回复将引导收尾；90 分钟时自动结束。</p>
      <div class="interview-messages" aria-label="面试对话" aria-live="polite" aria-relevant="additions text">
        <article v-for="item in session.messages" :key="item.id" class="interview-message" :class="item.role">
          <h3>{{ item.role === 'assistant' ? '面试官' : '我的回答' }}</h3><p>{{ item.content }}</p>
        </article>
        <p v-if="session.inflight" class="muted" role="status">面试官正在思考…</p>
      </div>
      <section v-if="session.status === 'active'" class="settings-section interview-composer">
        <p v-if="session.error" class="inline-error" role="alert">{{ session.error }}</p>
        <label for="interview-answer">我的回答</label>
        <textarea id="interview-answer" ref="answerInput" v-model="answer" rows="7" maxlength="12000" :disabled="!canAnswer" placeholder="结合具体背景、个人决策和验证结果作答…" />
        <p class="muted">{{ answer.length }} / 12,000 字符 · 回车换行，点击按钮提交。尚未提交的文字不会保存。</p>
        <button v-if="pending && !session.inflight" class="primary" :disabled="busy" @click="submit">重试本次回答</button>
        <button v-else class="primary" :disabled="!canAnswer || !answer.trim()" @click="submit">提交回答</button>
      </section>
      <section v-if="session.status === 'ended'" class="settings-section" aria-live="polite">
        <p>{{ { user_ended: '你已主动结束本场面试。', time_limit: '已达到 90 分钟上限，面试自动结束。', completed: '面试官已完成本场面试。', server_restart: '服务重启，本场面试已结束。' }[session.end_reason || ''] || '本场面试已结束。' }}{{ session.review_reason === 'transcript_unavailable' ? '本场对话未能保存。' : '对话已保存。' }}</p>
        <InterviewReviewPanel :session="session" :busy="busy" @retry="retryReview" />
        <button class="secondary" @click="session = null; pending = null; answer = ''; loadResumes()">开始另一场面试</button>
      </section>
    </template>
  </div>
</template>

<style scoped>
.interview-history ul { list-style: none; padding: 0; display: grid; gap: 8px; }
.interview-history button { max-width: 100%; white-space: normal; text-align: left; overflow-wrap: anywhere; }
.interview-page { max-width: 1000px; }
.interview-setup select { width: 100%; margin: 8px 0 16px; }
.interview-status, .interview-actions { display: flex; gap: 16px; align-items: center; justify-content: space-between; flex-wrap: wrap; }
.interview-status h2 { margin-bottom: 8px; }
.interview-status p { margin-bottom: 0; }
.interview-clock { font-variant-numeric: tabular-nums; }
.interview-messages { display: grid; gap: 16px; margin: 20px 0; }
.interview-message { padding: 20px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); min-width: 0; }
.interview-message.user { margin-left: 40px; }
.interview-message.assistant { margin-right: 40px; }
.interview-message h3 { margin: 0 0 10px; font-size: 14px; }
.interview-message p { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.7; }
.interview-composer textarea { width: 100%; margin-top: 8px; resize: vertical; }
@media (max-width: 600px) { .interview-message.user { margin-left: 12px; } .interview-message.assistant { margin-right: 12px; } .interview-message { padding: 14px; } }
</style>
