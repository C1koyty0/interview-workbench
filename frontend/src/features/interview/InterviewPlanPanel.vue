<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { generatePlan, retryPlan, getPlanPreparation } from './api'
import type { PlanPreparation } from './types'

const props = defineProps<{ resumeId: number; resumeStatus: string; analysisUpdatedAt: string | null }>()
const preparation = ref<PlanPreparation | null>(null)
const loading = ref(false)
const submitting = ref(false)
const error = ref('')
const pendingRequestId = ref<string | null>(null)
const pendingRetry = ref(false)
const active = computed(() => ['queued', 'running'].includes(preparation.value?.latest?.status || ''))
let poll: number | undefined
let revision = 0
let disposed = false

function stopPolling() {
  window.clearTimeout(poll)
}

async function load() {
  const current = revision
  const resumeId = props.resumeId
  loading.value = true
  stopPolling()
  try {
    const result = await getPlanPreparation(resumeId)
    if (disposed || current !== revision) return
    preparation.value = result
    error.value = ''
  } catch (cause) {
    if (disposed || current !== revision) return
    error.value = (cause as Error).message
  } finally {
    if (!disposed && current === revision) {
      loading.value = false
      if (active.value || ['queued', 'running'].includes(props.resumeStatus)) poll = window.setTimeout(load, 2000)
    }
  }
}

async function generate(retry = false) {
  if (submitting.value || active.value || (!retry && !preparation.value?.eligible)) return
  const current = revision
  const resumeId = props.resumeId
  submitting.value = true
  error.value = ''
  if (pendingRetry.value !== retry) pendingRequestId.value = null
  pendingRetry.value = retry
  pendingRequestId.value ||= crypto.randomUUID()
  try {
    const result = retry && preparation.value?.latest
      ? await retryPlan(preparation.value.latest.id, pendingRequestId.value)
      : await generatePlan(resumeId, pendingRequestId.value)
    if (disposed || current !== revision) return
    pendingRequestId.value = null
    preparation.value = { ...preparation.value!, latest: result.plan }
    await load()
  } catch (cause) {
    if (!disposed && current === revision) error.value = (cause as Error).message
  } finally {
    if (!disposed && current === revision) submitting.value = false
  }
}

watch(() => [props.resumeId, props.resumeStatus, props.analysisUpdatedAt], () => {
  revision++
  preparation.value = null
  submitting.value = false
  pendingRequestId.value = null
  error.value = ''
  void load()
}, { immediate: true })

onUnmounted(() => {
  disposed = true
  revision++
  stopPolling()
})
</script>

<template>
  <section class="plan-preparation" aria-labelledby="plan-preparation-title" aria-live="polite">
    <h3 id="plan-preparation-title">面试计划</h3>
    <p class="muted">简历深挖完成后即可生成包含考察维度、4–8 个主问题和评分标准的计划，无需等待优化建议。后续面试优先复用可用计划。开启自主选材后，能力档案或知识材料变化时会重新规划。问题和标准仅供面试官内部使用。</p>
    <p v-if="!preparation && loading" class="muted">正在查询准备状态…</p>
    <template v-if="preparation">
      <p v-if="!preparation.eligible" class="muted">{{ preparation.reason }}</p>
      <p v-else-if="active" class="muted">正在生成完整面试计划，可离开页面，结果会保留。</p>
      <p v-else-if="preparation.latest?.status === 'failed'" class="inline-error">{{ preparation.latest.error }}</p>
      <p v-else-if="preparation.available">面试计划已保存，后续面试将复用此计划。</p>
      <p v-else class="muted">当前没有可复用的面试计划。也可以直接开始面试，系统会先生成并保存完整计划。</p>
      <p v-if="preparation.latest?.status === 'failed' && preparation.available" class="muted">上次成功的计划仍已保留，后续面试继续使用该计划。</p>
      <button v-if="preparation.retryable" class="secondary" :disabled="active || submitting || loading" @click="generate(true)">重试未完成步骤</button>
      <button class="secondary" :disabled="!preparation.eligible || active || submitting || loading" @click="generate()">
        {{ submitting || active ? '正在生成计划…' : preparation.available ? '重新生成计划' : '生成面试计划' }}
      </button>
    </template>
    <p v-if="error" class="inline-error" role="alert">{{ error }}</p>
    <button v-if="error" class="secondary" :disabled="loading || submitting" @click="load">刷新准备状态</button>
  </section>
</template>

<style scoped>
.plan-preparation {
  margin: 20px 0;
  padding: 16px 0;
  border-top: 1px solid var(--border);
  border-bottom: 1px solid var(--border);
}
.plan-preparation p {
  overflow-wrap: anywhere;
}
</style>
