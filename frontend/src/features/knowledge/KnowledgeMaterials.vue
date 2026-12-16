<script setup lang="ts">
import { computed, ref } from 'vue'
import type { Material } from './types'

const props = defineProps<{ materials: Material[]; selected: string; checked: string[]; busy: boolean }>()
const emit = defineEmits<{ select: [id: string]; check: [id: string, value: boolean] }>()
const domain = ref('')
const status = ref('all')
const domains = computed(() => [...new Set(props.materials.map(item => item.domain))])
const filtered = computed(() => props.materials.filter(item => {
  const value = item.status
  return (!domain.value || item.domain === domain.value) && (
    status.value === 'all'
    || (status.value === 'unextracted' && !value.extracted)
    || (status.value === 'unreviewed' && value.extracted && !value.reviewed)
    || (status.value === 'attention' && value.reviewed && value.uncertain + value.reject > 0)
    || (status.value === 'published' && value.published > 0))
}))

function badge(item: Material): { text: string; style: string } {
  const status = item.status
  if (!status.extracted) return { text: '未提炼', style: '' }
  if (!status.reviewed) return { text: '待复核', style: 'pending' }
  if (status.reject + status.uncertain > 0) return { text: '有待定或拒绝', style: 'pending' }
  if (status.published > 0) return { text: '已发布', style: 'complete' }
  return { text: '复核有阻断', style: 'error' }
}
</script>

<template>
  <section class="settings-section materials-list">
    <h2>资料目录 · {{ materials.length }}</h2>
    <label>领域
      <select v-model="domain"><option value="">全部领域</option><option v-for="name in domains" :key="name" :value="name">{{ name }}</option></select>
    </label>
    <label>状态
      <select v-model="status">
        <option value="all">全部</option><option value="unextracted">未提炼</option>
        <option value="unreviewed">待复核</option><option value="attention">有待定或拒绝</option><option value="published">已发布</option>
      </select>
    </label>
    <p class="muted">已勾选 {{ checked.length }} 份用于批次；筛选不会清除勾选。</p>
    <p v-if="!materials.length" class="empty">暂无资料，请前往“导入与加工”上传 PDF。</p>
    <p v-else-if="!filtered.length" class="empty">没有符合筛选条件的资料。</p>
    <div v-for="item in filtered" :key="item.id" class="material-row" :class="{ chosen: selected === item.id }">
      <input type="checkbox" :aria-label="'勾选 ' + item.name" :checked="checked.includes(item.id)"
        :disabled="busy" @change="emit('check', item.id, ($event.target as HTMLInputElement).checked)" />
      <button :disabled="busy" @click="emit('select', item.id)">
        <strong>{{ item.name }}</strong>
        <span class="muted">{{ item.domain }} · {{ item.status.claims }} 条候选 · {{ item.status.published }} 条发布</span>
        <span class="badge" :class="badge(item).style">{{ badge(item).text }}</span>
      </button>
    </div>
  </section>
</template>

<style scoped>
.materials-list { min-width: 0; max-width: none; }
.material-row { display: flex; align-items: flex-start; gap: 8px; padding: 12px; margin: 10px 0; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); }
.material-row.chosen { border-color: var(--accent); background: var(--accent-soft); }
.material-row input { width: auto; margin: 4px 0 0; padding: 0; }
.material-row button { display: flex; flex-direction: column; align-items: flex-start; gap: 8px; text-align: left; min-width: 0; padding: 0; border: 0; background: transparent; overflow-wrap: anywhere; }
strong { font-size: 13px; }
</style>
