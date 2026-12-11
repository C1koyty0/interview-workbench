<script setup lang="ts">
import { computed } from 'vue'
import type { InterviewSession } from './types'
const props = defineProps<{ session: InterviewSession; busy: boolean }>()
defineEmits<{ (event: 'retry'): void }>()
const assessment = computed(() => props.session.review?.tasks.assessment)
const questions = computed(() => props.session.review?.tasks.questions)
const mainReviews = computed(() => questions.value?.result?.main_question_reviews)
function questionText(id: string) {
  return props.session.messages.find(item => item.question_id === id)?.content || '面试问题'
}
function mainQuestionText(id: string) {
  return props.session.examination?.questions.find(item => item.id === id)?.question
    || props.session.messages.find(item => item.main_question_id === id && item.kind === 'main_question')?.content
    || '面试主问题'
}
function mainQuestionNumber(id: string, fallback: number) {
  const index = props.session.examination?.questions.findIndex(item => item.id === id) ?? -1
  return index >= 0 ? index + 1 : fallback + 1
}
</script>

<template>
  <div class="review-panel">
    <h2>整场点评</h2>
    <p v-if="session.review_status === 'skipped'" class="muted">
      {{ session.review_reason === 'insufficient_rounds' ? '交互不足 3 轮，未生成点评。' : '本场缺少完整对话，无法生成点评。' }}
    </p>
    <p v-else-if="['queued', 'running'].includes(session.review_status)" role="status">正在生成点评，已完成的部分会先展示。</p>
    <template v-else-if="session.review_status === 'failed'">
      <p class="inline-error" role="alert">点评未完成，已成功的结果已保留。</p>
      <button class="secondary" :disabled="busy" @click="$emit('retry')">重试失败的点评</button>
    </template>
    <template v-if="assessment?.result">
      <h3>综合表现</h3>
      <p class="review-score">{{ assessment.result.overall_score == null ? '暂无法评分' : `${assessment.result.overall_score.toFixed(1)} / 10` }}</p>
      <p v-if="assessment.result.score_reason" class="muted">{{ assessment.result.score_reason }}</p>
      <p class="muted">总分为已考察维度的平均分，未考察维度不计入。</p>
      <p>{{ assessment.result.overall_review }}</p>
      <div class="dimension-grid">
        <article v-for="dimension in assessment.result.dimensions" :key="dimension.dimension" class="dimension-card">
          <h3>{{ dimension.dimension }} · {{ dimension.assessed ? `${dimension.score} / 10` : '未考察' }}</h3>
          <p v-if="dimension.review">{{ dimension.review }}</p>
          <p v-else class="muted">本场没有足够的已作答考察证据。</p>
        </article>
      </div>
    </template>
    <p v-if="assessment?.error" class="inline-error">整体与维度点评：{{ assessment.error }}</p>
    <template v-if="mainReviews">
      <h3>主问题点评</h3>
      <p class="muted">每项点评结合主问题及后续追问中的完整回答。</p>
      <article v-for="(item, index) in mainReviews" :key="item.main_question_id" class="question-review">
        <h4>主问题 {{ mainQuestionNumber(item.main_question_id, index) }}</h4>
        <p class="muted">{{ mainQuestionText(item.main_question_id) }}</p>
        <p>{{ item.review }}</p>
      </article>
      <p v-if="!mainReviews.length && questions?.status === 'complete'" class="muted">本场没有形成可点评的主问题回答。</p>
    </template>
    <template v-else-if="questions?.result?.question_reviews">
      <h3>逐题点评</h3>
      <article v-for="(item, index) in questions.result.question_reviews" :key="item.question_id" class="question-review">
        <h4>问题 {{ index + 1 }}</h4>
        <p class="muted">{{ questionText(item.question_id) }}</p>
        <p>{{ item.review }}</p>
      </article>
    </template>
    <p v-if="questions?.error" class="inline-error">{{ mainReviews ? '主问题点评' : '逐题点评' }}：{{ questions.error }}</p>
  </div>
</template>

<style scoped>
.review-panel { margin: 24px 0; overflow-wrap: anywhere; }
.review-panel p { white-space: pre-wrap; line-height: 1.7; }
.review-score { font-size: 28px; font-weight: 700; }
.dimension-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(240px, 100%), 1fr)); gap: 12px; }
.dimension-card, .question-review { min-width: 0; padding: 16px; border: 1px solid var(--border); border-radius: 8px; margin-bottom: 12px; }
h4 { margin-top: 0; }
</style>
