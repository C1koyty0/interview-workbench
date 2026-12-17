<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { getMaterial, KnowledgeError } from './api'
import KnowledgeClaim from './KnowledgeClaim.vue'
import type { MaterialDetail, Source } from './types'

const props = defineProps<{ id: string; version: number; model: string }>()
const emit = defineEmits<{ changed: []; process: []; unavailable: [message: string]; busy: [value: boolean] }>()
const detail = ref<MaterialDetail | null>(null)
const loading = ref(false)
const error = ref('')
let revision = 0
let disposed = false
const sources = computed<Source[]>(() => {
  const source = detail.value?.material
  if (!source) return []
  if (source.sources) return source.sources
  return source.source ? [{ source: source.source, page_start: source.page_start!, page_end: source.page_end! }] : []
})

async function load(clear = false) {
  const current = ++revision
  if (clear) detail.value = null
  loading.value = true
  error.value = ''
  try {
    const result = await getMaterial(props.id, props.model)
    if (!disposed && current === revision) detail.value = result
  } catch (cause) {
    if (disposed || current !== revision) return
    error.value = (cause as Error).message
    if (cause instanceof KnowledgeError && cause.code === 'unconfigured') emit('unavailable', cause.message)
  } finally {
    if (!disposed && current === revision) loading.value = false
  }
}

function changed() {
  emit('changed')
}

watch(() => [props.id, props.model], () => { void load(true) }, { immediate: true })
watch(() => props.version, () => { void load() })
onUnmounted(() => { disposed = true; revision++ })
</script>

<template>
  <section class="settings-section material-detail" aria-live="polite">
    <p v-if="loading" class="muted">正在加载资料…</p>
    <p v-if="error" class="inline-error" role="alert">{{ error }}</p>
    <button v-if="error" class="secondary" :disabled="loading" @click="load()">重试详情读取</button>
    <template v-if="detail">
      <h2>{{ detail.material.name }}</h2>
      <p class="muted">{{ detail.material.domain }}</p>
      <h3>来源原文</h3>
      <ul class="muted">
        <li v-for="(source, index) in sources" :key="index">{{ source.source }} · 第 {{ source.page_start }}–{{ source.page_end }} 页</li>
      </ul>
      <pre class="source-text">{{ detail.material.content }}</pre>
      <template v-if="!detail.candidate">
        <p class="empty">尚无当前有效的候选结论。请前往“导入与加工”执行提炼。</p>
        <button class="secondary" @click="emit('process')">前往导入与加工</button>
      </template>
      <template v-else-if="!detail.review || !detail.effective">
        <h3>候选结论 · 尚无完整有效复核</h3>
        <article v-for="claim in detail.candidate.claims" :key="claim.id" class="pending-claim">
          <strong>{{ claim.conclusion }}</strong>
          <blockquote>{{ claim.quote }}</blockquote>
        </article>
        <p class="empty">当前没有完整有效的模型复核，不能提交人工决定。请前往“导入与加工”执行复核。</p>
        <button class="secondary" @click="emit('process')">前往导入与加工</button>
      </template>
      <template v-else>
        <h3>逐条复核 · {{ detail.candidate.claims.length }} 条</h3>
        <KnowledgeClaim
          v-for="claim in detail.candidate.claims" :key="claim.id"
          :claim="claim" :review="detail.review[claim.id]!" :effective="detail.effective[claim.id]!"
          :model="model"
          @changed="changed" @unavailable="emit('unavailable', $event)" @busy="emit('busy', $event)"
        />
      </template>
    </template>
  </section>
</template>

<style scoped>
.material-detail { max-width: none; min-width: 0; overflow-wrap: anywhere; }
.source-text { white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; font-size: 13px; line-height: 1.8; max-height: 420px; overflow-y: auto; padding: 14px; background: var(--surface-muted); border: 1px solid var(--border); border-radius: 6px; }
.pending-claim { padding: 14px 0; border-top: 1px solid var(--border); }
blockquote { margin: 12px 0; padding: 12px; background: var(--surface-muted); border-left: 3px solid var(--quote-border); white-space: pre-wrap; }
.inline-error { color: var(--danger-ink); }
</style>
