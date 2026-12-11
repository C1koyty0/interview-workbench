import type { PlanPreparation, PlanStatus } from './types'

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch('/api/interview-plans' + path, {
    ...options,
    headers: { 'Content-Type': 'application/json' },
  })
  if (!response.ok) {
    const body = await response.json().catch(() => ({}))
    throw new Error(typeof body.detail === 'string' ? body.detail : `请求失败 (${response.status})`)
  }
  return response.json()
}

export function getPlanPreparation(resumeId: number): Promise<PlanPreparation> {
  return request(`?resume_id=${resumeId}`)
}

export function generatePlan(resumeId: number, requestId: string): Promise<{ plan: PlanStatus; reused: boolean }> {
  return request('', { method: 'POST', body: JSON.stringify({ resume_id: resumeId, request_id: requestId }) })
}

export function retryPlan(planId: number, requestId: string): Promise<{ plan: PlanStatus; reused: boolean }> {
  return request(`/${planId}/retry`, { method: 'POST', body: JSON.stringify({ request_id: requestId }) })
}

async function sessionRequest<T>(path: string, token?: string, body?: unknown): Promise<T> {
  const response = await fetch('/api/interviews' + path, {
    method: body === undefined ? 'GET' : 'POST',
    headers: { 'Content-Type': 'application/json', ...(token ? { 'X-Interview-Token': token } : {}) },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  })
  if (!response.ok) {
    const data = await response.json().catch(() => ({}))
    throw new Error(typeof data.detail === 'string' ? data.detail : `请求失败 (${response.status})`)
  }
  return response.json()
}

export const startInterview = (resumeId: number, requestId: string) =>
  sessionRequest<import('./types').InterviewSession>('', undefined, { resume_id: resumeId, request_id: requestId })
export const getInterview = (id: string, token?: string) =>
  sessionRequest<import('./types').InterviewSession>(`/${id}`, token)
export const enterInterview = (id: string, token: string) =>
  sessionRequest<import('./types').InterviewSession>(`/${id}/enter`, token, {})
export const answerInterview = (id: string, token: string, requestId: string, text: string) =>
  sessionRequest<import('./types').InterviewSession>(`/${id}/answers`, token, { request_id: requestId, text })
export const endInterview = (id: string, token: string) =>
  sessionRequest<import('./types').InterviewSession>(`/${id}/end`, token, {})

export const listInterviews = (offset = 0) =>
  sessionRequest<import('./types').InterviewHistory>(`?offset=${offset}&limit=10`)
export const retryInterviewReview = (id: string) =>
  sessionRequest<import('./types').InterviewSession>(`/${id}/review/retry`, undefined, {})
