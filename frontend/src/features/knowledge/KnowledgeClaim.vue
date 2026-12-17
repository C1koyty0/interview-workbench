<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { getDecisions, KnowledgeError, saveDecision } from './api'
import { decisionLabels, formatTime } from './types'
import type { AuditEntry, Claim, Decision, Effective, ReviewEntry } from './types'

const props = defineProps<{ claim: Claim; review: ReviewEntry; effective: Effective; model: string }>()
const emit = defineEmits<{ changed: []; unavailable: [message: string]; busy: [value: boolean] }>()
const decision = ref<Decision | ''>('')
const reason = ref('')
const submitting = ref(false)
const error = ref('')
const history = ref<AuditEntry[] | null>(null)
const historyLoading = ref(false)
const historyError = ref('')
const historyOpen = ref(false)
let revision = 0
let historyRevision = 0
let disposed = false

function report(cause: unknown): string {
  if (cause instanceof KnowledgeError && cause.code === 'unconfigured') emit('unavailable', cause.message)
  return (cause as Error).message
}

async function loadHistory() {
  const current = revision
  const request = ++historyRevision
  historyLoading.value = true
  historyError.value = ''
  try {
    const result = await getDecisions(props.claim.id, props.model)
    if (!disposed && current === revision && request === historyRevision) history.value = result
  } catch (cause) {
    if (!disposed && current === revision && request === historyRevision) historyError.value = report(cause)
  } finally {
    if (!disposed && current === revision && request === historyRevision) historyLoading.value = false
  }
}

function toggleHistory(event: Event) {
  historyOpen.value = (event.target as HTMLDetailsElement).open
  if (historyOpen.value && !history.value && !historyLoading.value) void loadHistory()
}

async function submit() {
  if (submitting.value || !decision.value || !reason.value.trim()) return
  if (decision.value === 'accept' && props.effective.blockers.length) {
    error.value = '当前候选有阻断问题，不能接受；请查看上方原因。'
    return
  }
  const current = revision
  submitting.value = true
  emit('busy', true)
  error.value = ''
  try {
    await saveDecision(props.claim.id, decision.value, reason.value.trim(), props.model)
    if (disposed || current !== revision) return
    decision.value = ''
    reason.value = ''
    history.value = null
    if (historyOpen.value) void loadHistory()
    emit('changed')
  } catch (cause) {
    if (!disposed && current === revision) error.value = report(cause)
  } finally {
    if (!disposed) {
      if (current === revision) submitting.value = false
      emit('busy', false)
    }
  }
}

watch([() => props.claim.id, () => props.model], () => {
  revision++
  historyRevision++
  history.value = null
  historyLoading.value = false
  historyError.value = ''
  error.value = ''
  reason.value = ''
  decision.value = ''
  if (historyOpen.value) void loadHistory()
}, { immediate: true })

onBeforeUnmount(() => {
  disposed = true
  revision++
  historyRevision++
  if (submitting.value) emit('busy', false)
})
</script>

<template>
  <article class="claim">
    <h3>{{ claim.conclusion }}</h3>
    <p class="muted">精确引文</p>
    <blockquote>{{ claim.quote }}</blockquote>
    <p><strong>模型复核：</strong>{{ decisionLabels[review.decision] }} · {{ review.reason }}</p>
    <p v-if="review.issues.length"><strong>问题：</strong>{{ review.issues.join('；') }}</p>
    <p><strong>当前决定：</strong>{{ decisionLabels[effective.decision] }}（{{ effective.origin === 'human' ? '人工' : '模型' }}）
      <span class="badge" :class="effective.publishable ? 'complete' : 'pending'">{{ effective.publishable ? '已发布' : '未发布' }}</span>
    </p>
    <p v-if="effective.blockers.length" class="inline-error">
      不能接受：{{ effective.blockers.map(code => code === 'issues' ? '模型复核仍有阻断问题' : '引文为空或不在原文中').join('；') }}。
    </p>
    <form @submit.prevent="submit">
      <label>人工决定
        <select v-model="decision" :disabled="submitting">
          <option value="" disabled>请选择人工决定</option>
          <option value="accept" :disabled="effective.blockers.length > 0">接受</option>
          <option value="reject">拒绝</option>
          <option value="uncertain">待定</option>
        </select>
      </label>
      <label>理由<textarea v-model="reason" rows="2" maxlength="4000" required :disabled="submitting" /></label>
      <button class="primary" :disabled="submitting || !decision || !reason.trim() || (decision === 'accept' && effective.blockers.length > 0)">
        {{ submitting ? '正在保存…' : '保存人工决定' }}
      </button>
    </form>
    <p v-if="error" class="inline-error" role="alert">{{ error }}</p>
    <details @toggle="toggleHistory">
      <summary>人工决定审计历史</summary>
      <p class="muted">保留所有历史上下文的记录，不代表当前仍生效。</p>
      <p v-if="historyLoading" class="muted">正在加载…</p>
      <p v-if="historyError" class="inline-error">{{ historyError }}</p>
      <button v-if="historyError" class="secondary" :disabled="historyLoading" @click="loadHistory">重试历史读取</button>
      <p v-if="history && !history.length" class="empty">暂无人工决定。</p>
      <ol v-if="history">
        <li v-for="entry in history" :key="entry.sequence">
          <strong>{{ decisionLabels[entry.decision] }}</strong> · {{ formatTime(entry.created) }}
          <p>{{ entry.reason }}</p>
        </li>
      </ol>
    </details>
  </article>
</template>

<style scoped>
.claim { padding: 18px 0; border-top: 1px solid var(--border); overflow-wrap: anywhere; }
h3 { margin-top: 0; font-size: 15px; }
p { line-height: 1.65; }
blockquote { margin: 10px 0; padding: 12px; border-left: 3px solid var(--quote-border); background: var(--surface-muted); white-space: pre-wrap; }
form { margin: 18px 0; }
textarea { width: 100%; padding: 10px; resize: vertical; }
details { margin-top: 18px; }
summary { cursor: pointer; color: var(--link); }
li { margin: 12px 0; }
.badge { margin-left: 6px; }
.inline-error { color: var(--danger-ink); }
</style>
