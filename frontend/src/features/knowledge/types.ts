export type Decision = 'accept' | 'reject' | 'uncertain'
export type Stage = 'extract' | 'review' | 'all'
export type MaterialStatus = {
  extracted: boolean
  reviewed: boolean
  claims: number
  accept: number
  reject: number
  uncertain: number
  published: number
}
export type Material = { id: string; name: string; domain: string; summary: string; status: MaterialStatus }
export type Source = { source: string; page_start: number; page_end: number }
export type MaterialSource = Omit<Material, 'status'> & {
  content: string
  source?: string
  page_start?: number
  page_end?: number
  sources?: Source[]
}
export type Claim = { id: string; conclusion: string; quote: string }
export type ReviewEntry = { id: string; decision: Decision; reason: string; issues: string[] }
export type Effective = { decision: Decision; origin: 'human' | 'model'; publishable: boolean; blockers: ('issues' | 'quote')[] }
export type MaterialDetail = {
  material: MaterialSource
  candidate: { source: MaterialSource; claims: Claim[]; version: number } | null
  review: Record<string, ReviewEntry> | null
  effective: Record<string, Effective> | null
}
export type AuditEntry = {
  sequence: number
  claim_id: string
  decision: Decision
  reason: string
  actor: string
  created: string
  context: string
  review_context: string
}
export type Job = {
  id: string
  state: 'running' | 'succeeded' | 'failed' | 'interrupted'
  stage: Stage | null
  created: string | null
  progress: { completed: number; total: number; counts: Record<string, Record<string, number>> } | null
  error: string | null
}
export type Published = { id: string; name: string; domain: string; summary: string; content: string }

export const decisionLabels: Record<Decision, string> = { accept: '接受', reject: '拒绝', uncertain: '待定' }
export const stageLabels: Record<Stage, string> = { extract: '提炼', review: '复核', all: '提炼并复核' }
export const stateLabels: Record<Job['state'], string> = { running: '运行中', succeeded: '成功', failed: '失败', interrupted: '已中断' }
export function formatTime(value: string | null): string {
  if (!value) return '时间未知'
  // SQLite CURRENT_TIMESTAMP stores UTC without an explicit timezone.
  const timestamp = /^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$/.test(value) ? value.replace(' ', 'T') + 'Z' : value
  const date = new Date(timestamp)
  return Number.isNaN(date.getTime()) ? '时间格式无效' : date.toLocaleString('zh-CN')
}
