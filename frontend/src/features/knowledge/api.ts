import type { AuditEntry, Decision, Job, Material, MaterialDetail, Published, Stage } from './types'

export class KnowledgeError extends Error {
  constructor(public status: number, message: string, public code: string | null = null) {
    super(message)
  }
}

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const form = options?.body instanceof FormData
  const signal = !options?.method || options.method === 'GET' ? AbortSignal.timeout(15000) : undefined
  const timeoutError = () => new KnowledgeError(0, '知识库读取超时，请重试', 'timeout')
  let response: Response
  try {
    response = await fetch('/api/knowledge' + path, {
      ...options,
      signal,
      headers: form ? undefined : { 'Content-Type': 'application/json' },
    })
  } catch {
    if (signal?.aborted) throw timeoutError()
    throw new KnowledgeError(0, '知识库请求失败，请检查后端连接')
  }
  if (!response.ok) {
    const body = await response.json().catch(() => ({}))
    if (signal?.aborted) throw timeoutError()
    const detail = body?.detail
    const message = typeof detail === 'string' ? detail : detail?.message
    throw new KnowledgeError(response.status,
      typeof message === 'string' ? message : `请求失败 (${response.status})`,
      typeof detail?.code === 'string' ? detail.code : null)
  }
  try {
    return await response.json()
  } catch {
    if (signal?.aborted) throw timeoutError()
    throw new KnowledgeError(response.status, '知识库响应格式无效，请重试')
  }
}

function query(model: string, values: Record<string, string> = {}): string {
  const params = new URLSearchParams(values)
  if (model) params.set('review_model', model)
  const result = params.toString()
  return result ? '?' + result : ''
}

export const getMaterials = (model: string) => request<Material[]>('/materials' + query(model))
export const getMaterial = (id: string, model: string) =>
  request<MaterialDetail>('/materials/' + encodeURIComponent(id) + query(model))
export const getPublished = (model: string) => request<Published[]>('/published' + query(model))
export const getDecisions = (claimId: string, model: string) =>
  request<AuditEntry[]>('/decisions' + query(model, { claim_id: claimId }))
export const getJobs = () => request<Job[]>('/jobs')
export const getJob = (id: string) => request<Job>('/jobs/' + encodeURIComponent(id))
export const createJob = (selection: { all: true } | { ids: string[] }, stage: Stage, model: string) =>
  request<{ id: string; state: Job['state'] }>('/jobs', {
    method: 'POST', body: JSON.stringify({ ...selection, stage, ...(model ? { review_model: model } : {}) }),
  })
export const saveDecision = (claimId: string, decision: Decision, reason: string, model: string) =>
  request('/decisions', {
    method: 'POST',
    // The audit API still requires an actor. This local app has one operator.
    body: JSON.stringify({ claim_id: claimId, decision, reason, actor: 'local', ...(model ? { review_model: model } : {}) }),
  })
export function uploadMaterials(files: File[], replace = false): Promise<{ imported: number }> {
  const body = new FormData()
  for (const file of files) body.append('files', file)
  if (replace) body.append('replace', 'true')
  return request('/imports', { method: 'POST', body })
}

export function isReplacementConflict(cause: unknown): boolean {
  return cause instanceof KnowledgeError && cause.status === 409 && cause.code === 'replace_required'
}
